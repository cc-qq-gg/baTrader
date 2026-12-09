"""合成修复策略：能修的合并修，周期对不上这种修不了的要立刻停手并说清楚。

背景：live 只抓 strategy.interval 指定的周期。若有人改了配置周期（4h→1h）却留着
旧 CSV，合并会把两种周期混在一起，后面的校验/回测全部失真；每根新 bar 再重试一遍
也是白跑。这里的约定是：**先拦在合并前**，状态标 `interval_mismatch` 且不可重试，
`after_fetch` 在配置指纹不变时直接退避，不再起子进程。
"""

from __future__ import annotations

import json

import pandas as pd
import pytest

from batrader.data import build
from batrader.data.store import COLUMNS, atomic_write_csv, read_klines_csv

TOML = """
[strategy]
name = "repair"
universe = ["BTCUSDT", "ETHUSDT"]
interval = "4h"
momentum = "px_ma"
n = 2
entry = 0.03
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

[execution]
mode = "live"

[logging]
dir = "logs"
"""


def _cfg(tmp_path):
    from batrader.config import load_config

    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / "strategy.toml"
    path.write_text(TOML, encoding="utf-8")
    return load_config(path)


def _frame(times, price=100.0) -> pd.DataFrame:
    n = len(times)
    return pd.DataFrame({
        "candle_begin_time": pd.to_datetime(times),
        "open": [price] * n,
        "high": [price * 1.01] * n,
        "low": [price * 0.99] * n,
        "close": [price] * n,
        "volume": [1.0] * n,
    })[COLUMNS]


def _seed(cfg, symbol, df):
    atomic_write_csv(df, cfg.data.klines_path(symbol))


def test_existing_csv_on_wrong_interval_blocks_before_merge(tmp_path):
    cfg = _cfg(tmp_path)
    hourly = pd.date_range("2024-01-01", periods=6, freq="1h")
    for sym in cfg.strategy.universe:
        _seed(cfg, sym, _frame(hourly, price=90.0))
    before = {s: read_klines_csv(cfg.data.klines_path(s)) for s in cfg.strategy.universe}

    build.write_handoff(cfg, {
        s: _frame(pd.date_range("2024-01-01 04:00", periods=1, freq="4h"))
        for s in cfg.strategy.universe
    })
    status = build.build_once(cfg)

    assert status["status"] == "blocked"
    assert status["reason"] == "interval_mismatch"
    assert status["retryable"] is False
    assert sorted(status["mismatched"]) == sorted(cfg.strategy.universe)
    after = {s: read_klines_csv(cfg.data.klines_path(s)) for s in cfg.strategy.universe}
    for sym in cfg.strategy.universe:
        assert len(after[sym]) == len(before[sym]), "周期不匹配时一根都不许并进去"


def test_incoming_rows_on_wrong_interval_are_rejected(tmp_path):
    cfg = _cfg(tmp_path)
    hourly = pd.date_range("2024-01-01", periods=3, freq="1h")
    build.write_handoff(cfg, {
        s: _frame(hourly) for s in cfg.strategy.universe
    })

    status = build.build_once(cfg)

    assert status["status"] == "blocked"
    assert status["reason"] == "interval_mismatch"
    assert not cfg.data.klines_path("BTCUSDT").exists(), "坏周期不能创建归档 CSV"


def test_after_fetch_backs_off_until_config_fingerprint_changes(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    state = cfg.data.state_dir
    state.mkdir(parents=True, exist_ok=True)
    (state / build.STATUS_NAME).write_text(json.dumps({
        "status": "blocked", "reason": "interval_mismatch",
        "retryable": False, "fingerprint": build.config_fingerprint(cfg),
    }), encoding="utf-8")
    monkeypatch.setattr(build, "_spawn", lambda c: pytest.fail("退避期间不许起子进程"))

    frames = {s: _frame(pd.date_range("2024-02-01", periods=1, freq="4h"))
              for s in cfg.strategy.universe}
    res = build.after_fetch(cfg, frames, local_last={"BTCUSDT": None, "ETHUSDT": None})

    assert res == {"ok": False, "reason": "blocked_interval_mismatch"}
    assert not build.handoff_path(cfg).exists()

    # 配置一改指纹就变，允许再试一次
    (state / build.STATUS_NAME).write_text(json.dumps({
        "status": "blocked", "reason": "interval_mismatch",
        "retryable": False, "fingerprint": "old-config",
    }), encoding="utf-8")
    calls = []
    monkeypatch.setattr(build, "_spawn", lambda c: calls.append(c) or {"pid": 4242, "started_at": "now"})

    res = build.after_fetch(cfg, frames, local_last={"BTCUSDT": None, "ETHUSDT": None})

    assert res["ok"] is True and res["pid"] == 4242
    assert len(calls) == 1 and build.handoff_path(cfg).exists()
