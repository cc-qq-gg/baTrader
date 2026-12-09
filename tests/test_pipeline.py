from __future__ import annotations

from datetime import datetime

import pandas as pd

from batrader.config import load_config
from batrader.data import pipeline
from batrader.data.store import COLUMNS, atomic_write_csv, read_json

TOML = """
[strategy]
name = "demo"
universe = ["BTCUSDT"]
interval = "4h"
momentum = "px_ma"
n = 20
entry = 0.03
exit = 0.0
top_k = 1
cost_bps = 10.0
cost_bps_stress = 20.0
start = "2020-01-01"
oos_start = "2020-02-01"

[data]
raw_dir = "data/raw"
klines_dir = "data/klines"
manifest_dir = "data/manifests"
backtest_dir = "data/backtest"
state_dir = "data/state"
max_staleness_hours = 30

[execution]
mode = "paper"
data_api_base = "https://data-api.binance.vision"
"""


def _cfg(tmp_path):
    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / "strategy.toml"
    path.write_text(TOML, encoding="utf-8")
    return load_config(path)


STEP_MS = 4 * 3600 * 1000


def _ms(ts: str) -> int:
    return int(pd.Timestamp(ts).value // 1_000_000)


def _bar(ts: str, close: float, *, step_ms: int = STEP_MS) -> list:
    ms = _ms(ts)
    # closeTime = open + 周期 - 1ms，与 Binance REST 一致
    return [ms, close, close, close, close, 1.0, ms + step_ms - 1, 0, 0, 0, 0, 0]


class _Resp:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class _Client:
    def __init__(self, payload=None, error: Exception | None = None, server_ms: int | None = None):
        self.payload = payload if payload is not None else []
        self.error = error
        self.server_ms = server_ms
        self.calls: list[dict] = []

    def get(self, url, params=None):
        self.calls.append({"url": url, "params": params})
        if self.error is not None:
            raise self.error
        if url.endswith("/api/v3/time"):
            if self.server_ms is None:
                raise RuntimeError("no /time")
            return _Resp({"serverTime": self.server_ms})
        return _Resp(self.payload)


def _seed(cfg, rows: list[tuple[str, float]], symbol: str = "BTCUSDT"):
    df = pd.DataFrame(
        {
            "candle_begin_time": pd.to_datetime([r[0] for r in rows]),
            "open": [r[1] for r in rows],
            "high": [r[1] for r in rows],
            "low": [r[1] for r in rows],
            "close": [r[1] for r in rows],
            "volume": 1.0,
        }
    )[COLUMNS]
    atomic_write_csv(df, cfg.data.klines_path(symbol))


def test_load_panel_last_times_ignore_ffill(tmp_path):
    """ffill 会把滞后标的伪装成最新，last_times 必须回填填充前的真实末根。"""
    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / "strategy.toml"
    path.write_text(TOML.replace('universe = ["BTCUSDT"]', 'universe = ["BTCUSDT", "ETHUSDT"]'),
                    encoding="utf-8")
    cfg = load_config(path)
    _seed(cfg, [("2026-12-02 16:00", 1.0), ("2026-12-02 20:00", 1.0),
                ("2026-12-03 00:00", 2.0), ("2026-12-03 16:00", 3.0),
                ("2026-12-03 20:00", 4.0)])
    _seed(cfg, [("2026-12-02 16:00", 10.0), ("2026-12-02 20:00", 11.0),
                ("2026-12-03 00:00", 12.0), ("2026-12-03 16:00", 13.0)], symbol="ETHUSDT")

    lasts: dict[str, pd.Timestamp] = {}
    panel = pipeline.load_panel(cfg, last_times=lasts)

    assert pd.Timestamp(lasts["BTCUSDT"]) == pd.Timestamp("2026-12-03 20:00")
    assert pd.Timestamp(lasts["ETHUSDT"]) == pd.Timestamp("2026-12-03 16:00")
    assert panel.index[-1] == pd.Timestamp("2026-12-03 20:00")
    assert panel.at[panel.index[-1], "ETHUSDT"] == 13.0, "面板本身仍按 ffill 补齐"


def test_fetch_recent_appends_only_closed_new_bars(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg, [("2026-12-02 16:00", 1.0), ("2026-12-02 20:00", 1.0)])
    client = _Client(
        [
            _bar("2026-12-02 20:00", 7.0),  # 与本地同时间戳：不重写归档
            _bar("2026-12-03 00:00", 2.0),
            _bar("2026-12-03 20:00", 3.0),
            _bar("2026-12-04 00:00", 4.0),  # 尚未收盘
        ]
    )

    report = pipeline.fetch_recent(
        cfg, audit=_audit(tmp_path), client=client, now=datetime(2026, 12, 4, 2, 0)
    )

    row = report["BTCUSDT"]
    assert row["ok"] and row["rest_rows"] == 2
    assert pd.Timestamp(row["last"]) == pd.Timestamp("2026-12-03 20:00")
    df = pd.read_csv(cfg.data.klines_path("BTCUSDT"), parse_dates=["candle_begin_time"])
    assert len(df) == 4
    assert df["close"].iloc[1] == 1.0, "REST 不应覆盖归档已有 bar"
    assert df["close"].iloc[-1] == 3.0

    manifest = read_json(cfg.data.manifest_path("BTCUSDT"))
    assert manifest["rest_rows"] == 2
    assert pd.Timestamp(manifest["rest_last"]) == pd.Timestamp("2026-12-03 20:00")
    assert pd.Timestamp(manifest["last"]) == pd.Timestamp("2026-12-03 20:00")
    assert manifest["source"] == "vision"
    assert any(
        c["params"] and c["params"].get("symbol") == "BTCUSDT"
        for c in client.calls
    )


def test_fetch_recent_ignores_in_progress_bar_when_local_clock_ahead(tmp_path):
    """本机比交易所快：按本机 00:30 会把 20:00 bar 当收盘，交易所时钟仍在该 bar 内。"""
    cfg = _cfg(tmp_path)
    _seed(cfg, [("2026-12-02 20:00", 1.0)])
    client = _Client(
        [_bar("2026-12-03 20:00", 5.0)],  # closeTime 23:59:59.999
        server_ms=_ms("2026-12-03 23:30"),
    )

    report = pipeline.fetch_recent(
        cfg, audit=_audit(tmp_path), client=client, now=datetime(2026, 12, 4, 0, 30)
    )

    assert report["BTCUSDT"]["ok"] and report["BTCUSDT"]["rest_rows"] == 0
    assert pd.Timestamp(report["BTCUSDT"]["asof"]) == pd.Timestamp("2026-12-03 23:30")


def test_fetch_recent_accepts_closed_bar_when_local_clock_behind(tmp_path):
    """本机比交易所慢：按本机 23:00 会漏掉刚收盘的 bar，交易所时钟已过 closeTime。"""
    cfg = _cfg(tmp_path)
    _seed(cfg, [("2026-12-02 20:00", 1.0)])
    client = _Client(
        [_bar("2026-12-03 20:00", 5.0)],
        server_ms=_ms("2026-12-04 00:00:01"),
    )

    report = pipeline.fetch_recent(
        cfg, audit=_audit(tmp_path), client=client, now=datetime(2026, 12, 3, 23, 0)
    )

    assert report["BTCUSDT"]["ok"] and report["BTCUSDT"]["rest_rows"] == 1
    assert pd.Timestamp(report["BTCUSDT"]["last"]) == pd.Timestamp("2026-12-03 20:00")


def test_fetch_recent_no_new_bars_keeps_files(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg, [("2026-12-02 20:00", 1.0)])
    client = _Client([_bar("2026-12-02 20:00", 9.0)])

    report = pipeline.fetch_recent(
        cfg, audit=_audit(tmp_path), client=client, now=datetime(2026, 12, 3, 0, 0)
    )

    assert report["BTCUSDT"]["ok"] and report["BTCUSDT"]["rest_rows"] == 0
    assert not cfg.data.manifest_path("BTCUSDT").exists()


def test_fetch_recent_network_error_keeps_csv(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg, [("2026-12-02 20:00", 1.0)])
    before = cfg.data.klines_path("BTCUSDT").read_bytes()

    report = pipeline.fetch_recent(cfg, audit=_audit(tmp_path), client=_Client(error=RuntimeError("boom")))

    assert report["BTCUSDT"]["ok"] is False
    assert "boom" in report["BTCUSDT"]["error"]
    assert cfg.data.klines_path("BTCUSDT").read_bytes() == before


def test_fetch_recent_drops_last_bar_when_server_time_unavailable(tmp_path):
    """/time 不可用时不退回本机钟：丢弃最新一根（进行中），其余照常追加。"""
    cfg = _cfg(tmp_path)
    _seed(cfg, [("2026-12-02 20:00", 1.0)])
    client = _Client(
        [
            _bar("2026-12-02 20:00", 1.0),
            _bar("2026-12-03 00:00", 2.0),
            _bar("2026-12-03 20:00", 3.0),
            _bar("2026-12-04 00:00", 4.0),  # 进行中
        ]
    )

    report = pipeline.fetch_recent(
        cfg, audit=_audit(tmp_path), client=client, now=datetime(2026, 12, 3, 23, 30)
    )

    row = report["BTCUSDT"]
    assert row["ok"] and row["rest_rows"] == 2, "本机钟落后不应漏掉已收盘的 20:00 bar"
    assert pd.Timestamp(row["last"]) == pd.Timestamp("2026-12-03 20:00")
    assert row["asof"] is None and row["clock"] == "drop_last"
    log = next((tmp_path / "logs").glob("audit-*.jsonl")).read_text(encoding="utf-8")
    assert '"drop_last"' in log


def test_fetch_recent_without_clock_costs_one_bar_when_current_row_absent(tmp_path):
    """API 未返回进行中行时 drop-last 会多丢一根：安全但晚一根，可接受。"""
    cfg = _cfg(tmp_path)
    _seed(cfg, [("2026-12-02 20:00", 1.0)])
    client = _Client([_bar("2026-12-03 00:00", 2.0), _bar("2026-12-03 20:00", 3.0)])

    report = pipeline.fetch_recent(
        cfg, audit=_audit(tmp_path), client=client, now=datetime(2026, 12, 4, 2, 0)
    )

    row = report["BTCUSDT"]
    assert row["ok"] and row["rest_rows"] == 1
    assert pd.Timestamp(row["last"]) == pd.Timestamp("2026-12-03 00:00")


def test_fetch_all_merges_rest_report(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    archive = pd.DataFrame(
        {
            "candle_begin_time": pd.to_datetime(["2026-12-02 16:00", "2026-12-02 20:00"]),
            "open": [1.0, 1.0],
            "high": [1.0, 1.0],
            "low": [1.0, 1.0],
            "close": [1.0, 1.0],
            "volume": 1.0,
        }
    )[COLUMNS]

    monkeypatch.setattr(
        pipeline.vision,
        "fetch_symbol",
        lambda *a, **k: (
            archive,
            {"months": 0, "days": 2, "missing_days": ["2026-12-03"], "failed_days": []},
        ),
    )
    seen: dict = {}

    def fake_recent(cfg, audit, *, symbols=None, client=None, **kwargs):
        seen["symbols"] = symbols
        seen["client"] = client
        return {"BTCUSDT": {"ok": True, "rest_rows": 2, "rows": 4, "last": "2026-12-03 20:00:00"}}

    monkeypatch.setattr(pipeline, "fetch_recent", fake_recent)
    client = _Client()

    report = pipeline.fetch_all(cfg, _audit(tmp_path), client=client)

    assert seen["symbols"] == ["BTCUSDT"] and seen["client"] is client
    assert report["BTCUSDT"]["ok"] is True
    assert report["BTCUSDT"]["rest_rows"] == 2
    assert report["BTCUSDT"]["last"] == "2026-12-03 20:00:00"


def _audit(tmp_path):
    from batrader.logging_setup import AuditLog

    return AuditLog(tmp_path / "logs")
