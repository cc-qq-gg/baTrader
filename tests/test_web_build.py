"""live 抓完后的异步合成：把原始 REST 行并入 CSV，校验通过才重算回测产物。

背景：live 是唯一的数据抓取者，但它只把行情合进内存面板喂信号，从不落盘；
页面和回测看的是 data/klines/*.csv 与 data/backtest/result.json，于是数据永远停在
部署那天。这里约定：抓完把**未填充的原始行**交接出去，由独立子进程合并、校验、
重算回测；任何一步出问题都不能回传交易引擎。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from batrader.config import load_config
from batrader.data import build
from batrader.data.store import atomic_write_csv, read_klines_csv
from batrader.execution.exchange import BinanceExchange
from batrader.execution.live import LiveEngine
from batrader.logging_setup import AuditLog

TOML = """
[strategy]
name = "demo"
universe = ["BTCUSDT", "ETHUSDT"]
interval = "4h"
momentum = "px_ma"
n = 2
entry = 0.0
exit = 0.0
top_k = 1
cost_bps = 10.0
cost_bps_stress = 20.0
start = "2024-01-01"
oos_start = "2024-01-01"

[data]
klines_dir = "data/klines"
manifest_dir = "data/manifests"
backtest_dir = "data/backtest"
state_dir = "data/state"
max_staleness_hours = 30

[execution]
mode = "live"
testnet = true
"""


def _cfg(tmp_path, universe='["BTCUSDT", "ETHUSDT"]'):
    (tmp_path / "config").mkdir(exist_ok=True)
    text = TOML.replace('universe = ["BTCUSDT", "ETHUSDT"]', f"universe = {universe}")
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(text, encoding="utf-8")
    return load_config(p)


def _frame(start="2024-01-01", periods=6, base=100.0, close=None):
    idx = pd.date_range(start, periods=periods, freq="4h")
    prices = base * np.exp(0.002 * np.arange(periods)) if close is None else np.asarray(close, dtype=float)
    return pd.DataFrame({
        "candle_begin_time": idx,
        "open": prices * 0.999,
        "high": prices * 1.01,
        "low": prices * 0.99,
        "close": prices,
        "volume": 1.0,
    })


def _seed(cfg, symbol, frame):
    atomic_write_csv(frame, cfg.data.klines_path(symbol))


def _audit(tmp_path):
    return AuditLog(tmp_path / "logs")


# ---------- 合并语义 ----------

def test_merge_dedupes_and_prefers_newest_values(tmp_path):
    cfg = _cfg(tmp_path, '["BTCUSDT"]')
    _seed(cfg, "BTCUSDT", _frame(periods=5))
    incoming = _frame(periods=6, close=[10, 11, 12, 13, 14, 15]).iloc[3:]  # t3..t5 覆盖且值不同

    report = build.merge_into_klines(cfg, {"BTCUSDT": incoming})

    df = read_klines_csv(cfg.data.klines_path("BTCUSDT"))
    assert len(df) == 6, "重叠时间戳只留一行"
    assert df["candle_begin_time"].is_monotonic_increasing
    assert df["close"].iloc[3:].tolist() == [13.0, 14.0, 15.0], "同一 bar 以最新抓取值为准"
    assert report["BTCUSDT"]["new_rows"] == 1, "只有 t5 是真正新增的 bar"


def test_merge_never_shrinks_existing_history(tmp_path):
    cfg = _cfg(tmp_path, '["BTCUSDT"]')
    _seed(cfg, "BTCUSDT", _frame(periods=10))
    incoming = _frame(periods=10).iloc[-1:]  # 只多带最后一根

    build.merge_into_klines(cfg, {"BTCUSDT": incoming})

    df = read_klines_csv(cfg.data.klines_path("BTCUSDT"))
    assert len(df) == 10, "REST 只返回尾部也不能把历史砍掉"
    assert str(df["candle_begin_time"].iloc[0]) == "2024-01-01 00:00:00"


def test_symbol_missing_from_handoff_is_left_untouched(tmp_path):
    cfg = _cfg(tmp_path)  # BTC + ETH
    _seed(cfg, "BTCUSDT", _frame(periods=5))
    _seed(cfg, "ETHUSDT", _frame(periods=5))
    before = cfg.data.klines_path("ETHUSDT").read_bytes()

    report = build.merge_into_klines(cfg, {"BTCUSDT": _frame(periods=6)})

    assert cfg.data.klines_path("ETHUSDT").read_bytes() == before
    assert report["ETHUSDT"]["error"] == "missing"


# ---------- 校验 / 对齐门控 ----------

def test_validation_error_blocks_backtest(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, '["BTCUSDT"]')
    bad = _frame(periods=6)
    bad.loc[2, "high"] = bad.loc[2, "low"] * 0.5  # OHLC 不自洽
    _seed(cfg, "BTCUSDT", bad)
    build.write_handoff(cfg, {"BTCUSDT": bad})
    called = []
    monkeypatch.setattr(build, "run_and_save", lambda *a, **k: called.append(1))

    status = build.build_once(cfg, _audit(tmp_path))

    assert status["status"] == "blocked" and status["reason"] == "validation"
    assert called == [], "坏数据不能落一份看起来正常的回测结果"


def test_unaligned_symbol_lasts_block_backtest(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    btc, eth = _frame(periods=6), _frame(periods=5)
    _seed(cfg, "BTCUSDT", btc)
    _seed(cfg, "ETHUSDT", eth)
    build.write_handoff(cfg, {"BTCUSDT": btc, "ETHUSDT": eth})
    called = []
    monkeypatch.setattr(build, "run_and_save", lambda *a, **k: called.append(1))

    status = build.build_once(cfg, _audit(tmp_path))

    assert status["status"] == "blocked" and status["reason"] == "unaligned"
    assert "ETHUSDT" in status["unaligned"]
    assert called == []


def test_aligned_data_runs_backtest_and_writes_status(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    frames = {"BTCUSDT": _frame(periods=8), "ETHUSDT": _frame(periods=8)}
    _seed(cfg, "BTCUSDT", frames["BTCUSDT"])
    _seed(cfg, "ETHUSDT", frames["ETHUSDT"])
    build.write_handoff(cfg, frames)
    seen = {}

    def fake_run(cfg_, panel, **kw):
        seen["rows"] = len(panel)
        return {"main": {"last": str(panel.index[-1]), "bars": len(panel), "total": 0.5}}

    monkeypatch.setattr(build, "run_and_save", fake_run)

    assert build.run(cfg.path) == 0

    status = json.loads(build.status_path(cfg).read_text(encoding="utf-8"))
    assert status["status"] == "ok" and status["bars"] == 8
    assert status["fingerprint"] == build.config_fingerprint(cfg)
    assert seen["rows"] >= 8


def test_config_fingerprint_tracks_strategy_fields(tmp_path):
    cfg = _cfg(tmp_path)
    other = _cfg(tmp_path)
    assert build.config_fingerprint(cfg) == build.config_fingerprint(other)


# ---------- 交接与单飞 ----------

def test_engine_writes_handoff_and_spawns_detached_builder(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, '["BTCUSDT"]')
    _seed(cfg, "BTCUSDT", _frame(periods=6))            # 本地到 t5
    frames = {"BTCUSDT": _frame(periods=7)}              # 交易所已到 t6
    panel = frames["BTCUSDT"].set_index("candle_begin_time")[["close"]].rename(columns={"close": "BTCUSDT"})
    calls = []

    class FakeExchange:
        def fetch_panel_with_frames(self, symbols, limit=500):
            return panel, frames, frames["BTCUSDT"]["candle_begin_time"].max() + pd.Timedelta(hours=4)

        def server_now(self):
            raise RuntimeError("no clock")

    class FakeProc:
        pid = 616161

    monkeypatch.setattr(build.subprocess, "Popen",
                        lambda cmd, **kw: calls.append(cmd) or FakeProc())

    engine = LiveEngine(cfg, exchange=FakeExchange(), audit=_audit(tmp_path), data_only=True)
    res = engine.step()

    assert res.reason == "data_only"
    handoff = json.loads(build.handoff_path(cfg).read_text(encoding="utf-8"))
    assert len(handoff["frames"]["BTCUSDT"]) == 7
    assert handoff["frames"]["BTCUSDT"][-1]["t"].startswith("2024-01-02T00:00")
    assert calls and calls[0][1:3] == ["-m", "batrader.data.build"]
    assert json.loads(build.marker_path(cfg).read_text(encoding="utf-8"))["pid"] == 616161


def test_after_fetch_skips_when_no_new_rows(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, '["BTCUSDT"]')
    frames = {"BTCUSDT": _frame(periods=6)}
    calls = []
    monkeypatch.setattr(build.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd))

    result = build.after_fetch(cfg, frames, local_last={"BTCUSDT": frames["BTCUSDT"]["candle_begin_time"].max()})

    assert result == {"ok": False, "reason": "no_new_rows"}
    assert calls == [] and not build.handoff_path(cfg).exists()


def test_after_fetch_respects_single_flight_marker(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, '["BTCUSDT"]')
    build.marker_path(cfg).parent.mkdir(parents=True)
    build.marker_path(cfg).write_text(json.dumps({
        "pid": os.getpid(),
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }), encoding="utf-8")
    calls = []
    monkeypatch.setattr(build.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd))

    result = build.after_fetch(cfg, {"BTCUSDT": _frame(periods=6)}, local_last={})

    assert result == {"ok": False, "reason": "already_running"}
    assert calls == []


def test_spawn_failure_is_isolated_and_handoff_kept(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, '["BTCUSDT"]')

    def boom(cmd, **kw):
        raise OSError("no fork")

    monkeypatch.setattr(build.subprocess, "Popen", boom)

    result = build.after_fetch(cfg, {"BTCUSDT": _frame(periods=6)}, local_last={})

    assert result["ok"] is False and result["reason"] == "spawn_error"
    assert build.handoff_path(cfg).exists(), "子进程起不来也要把交接留下，下轮还能补"


def test_frames_from_handoff_roundtrip(tmp_path):
    cfg = _cfg(tmp_path, '["BTCUSDT"]')
    frames = {"BTCUSDT": _frame(periods=4)}
    build.write_handoff(cfg, frames, dropped=pd.Timestamp("2024-01-02"))

    restored = build.frames_from_handoff(build.load_handoff(cfg))

    assert list(restored) == ["BTCUSDT"]
    assert restored["BTCUSDT"].equals(frames["BTCUSDT"].reset_index(drop=True))


# ---------- exchange 原始帧 ----------

class _RowsClient:
    def __init__(self, rows_by_symbol):
        self.rows = rows_by_symbol

    def fetch_ohlcv(self, symbol, timeframe, limit=500):
        return self.rows[symbol]


def _ccxt_rows(frame):
    return [
        [int(pd.Timestamp(t).timestamp() * 1000), o, h, l, c, v]
        for t, o, h, l, c, v in frame[
            ["candle_begin_time", "open", "high", "low", "close", "volume"]
        ].itertuples(index=False)
    ]


def test_fetch_panel_with_frames_drops_only_the_global_last_bar(tmp_path):
    cfg = _cfg(tmp_path)
    btc = _frame(periods=4)
    eth = _frame(periods=3)  # 落后的标的不能在全局丢弃时跟着少一根已收盘 bar
    client = _RowsClient({"BTC/USDT": _ccxt_rows(btc), "ETH/USDT": _ccxt_rows(eth)})
    exchange = BinanceExchange(cfg, client=client)

    panel, frames, dropped = exchange.fetch_panel_with_frames(["BTCUSDT", "ETHUSDT"])

    assert str(dropped) == str(btc["candle_begin_time"].iloc[-1])
    assert list(panel.index) == list(btc["candle_begin_time"].iloc[:-1])
    assert list(frames["BTCUSDT"]["candle_begin_time"]) == list(btc["candle_begin_time"].iloc[:-1])
    assert list(frames["ETHUSDT"]["candle_begin_time"]) == list(eth["candle_begin_time"])
    assert {"open", "high", "low", "close", "volume"} <= set(frames["ETHUSDT"].columns)
