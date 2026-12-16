"""6h 切换后的周期一致性护栏：旧周期 CSV/状态必须在读写入口被拦下。"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from batrader.config import load_config
from batrader.data import pipeline
from batrader.data.store import COLUMNS, atomic_write_csv
from batrader.execution.engine import PaperEngine
from batrader.execution.state import PaperState, save_state
from batrader.web import feed

TOML = """
[strategy]
name = "demo6h"
universe = ["BTCUSDT"]
interval = "{interval}"
momentum = "px_ma"
n = 2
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
paper_capital = 10000.0
data_api_base = "https://data-api.binance.vision"

[logging]
dir = "logs"
"""


def _cfg(tmp_path: Path, interval: str = "6h"):
    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / "strategy.toml"
    path.write_text(TOML.format(interval=interval), encoding="utf-8")
    return load_config(path)


def _seed(cfg, freq: str, periods: int = 12, symbol: str = "BTCUSDT"):
    idx = pd.date_range("2026-12-01", periods=periods, freq=freq)
    close = [100.0 + i for i in range(periods)]
    df = pd.DataFrame({
        "candle_begin_time": idx,
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": 1.0,
    })[COLUMNS]
    atomic_write_csv(df, cfg.data.klines_path(symbol))
    return df


class _Resp:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class _Client:
    def __init__(self, server_ms: int | None = None):
        self.server_ms = server_ms
        self.calls: list[dict] = []

    def get(self, url, params=None):
        self.calls.append({"url": url, "params": params})
        if url.endswith("/api/v3/time"):
            return _Resp({"serverTime": self.server_ms or 0})
        raise AssertionError("周期不匹配时不应请求 klines")

    def close(self):
        return None


def _audit(tmp_path):
    from batrader.logging_setup import AuditLog

    return AuditLog(tmp_path / "logs")


def test_load_panel_rejects_legacy_4h_csv_under_6h_config(tmp_path):
    cfg = _cfg(tmp_path, "6h")
    _seed(cfg, "4h", periods=8)
    with pytest.raises(RuntimeError) as exc:
        pipeline.load_panel(cfg)
    assert "interval_mismatch" in str(exc.value)
    assert "fetch --full" in str(exc.value)


def test_fetch_recent_refuses_mismatched_csv_without_touching_files(tmp_path):
    cfg = _cfg(tmp_path, "6h")
    _seed(cfg, "4h", periods=6)
    before = cfg.data.klines_path("BTCUSDT").read_bytes()
    client = _Client(server_ms=1764806400000)  # 2025-12-04 00:00 UTC

    report = pipeline.fetch_recent(cfg, _audit(tmp_path), client=client, now=pd.Timestamp("2025-12-04").to_pydatetime())

    row = report["BTCUSDT"]
    assert row["ok"] is False and row["reason"] == "interval_mismatch"
    assert cfg.data.klines_path("BTCUSDT").read_bytes() == before
    assert [c["url"] for c in client.calls] == ["https://data-api.binance.vision/api/v3/time"]


def test_fetch_all_non_full_refuses_mismatch_and_full_rewrites(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, "6h")
    _seed(cfg, "4h", periods=6)
    before = cfg.data.klines_path("BTCUSDT").read_bytes()

    fresh_idx = pd.date_range("2026-12-01", periods=12, freq="6h")
    fresh = pd.DataFrame({
        "candle_begin_time": fresh_idx,
        "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0,
    })[COLUMNS]
    monkeypatch.setattr(
        pipeline.vision, "fetch_symbol",
        lambda *a, **k: (fresh, {"months": 0, "days": 1, "missing_days": [], "failed_days": []}),
    )
    client = _Client()
    report = pipeline.fetch_all(cfg, _audit(tmp_path), client=client, recent=False)
    assert report["BTCUSDT"]["ok"] is False
    assert report["BTCUSDT"]["reason"] == "interval_mismatch"
    assert cfg.data.klines_path("BTCUSDT").read_bytes() == before

    report = pipeline.fetch_all(cfg, _audit(tmp_path), full=True, client=client, recent=False)
    assert report["BTCUSDT"]["ok"] is True
    assert report["BTCUSDT"]["mode_gap_ms"] == 6 * 3600_000
    df = pd.read_csv(cfg.data.klines_path("BTCUSDT"))
    assert len(df) == 12


def test_feed_rejects_legacy_4h_csv_under_6h_config(tmp_path):
    cfg = _cfg(tmp_path, "6h")
    _seed(cfg, "4h", periods=8)
    with pytest.raises(feed.FeedError) as exc:
        feed.load_series(cfg, "6h")
    assert "fetch --full" in str(exc.value)


def test_paper_engine_refuses_off_grid_state_interval(tmp_path):
    cfg = _cfg(tmp_path, "6h")
    _seed(cfg, "6h", periods=12, symbol="BTCUSDT")
    engine = PaperEngine(cfg)
    engine.notify_enabled = False
    st = PaperState(cash=10000.0, capital=10000.0)
    st.last_bar = "2026-12-02 20:00:00"  # 旧 4h 网格，不在 6h 网格上
    save_state(engine.state_path, st)

    res = engine.step(check_staleness=False)

    assert res.skipped is True
    assert res.reason == "state_interval_mismatch"
    assert res.processed == 0
    assert engine.load().last_bar == "2026-12-02 20:00:00"
