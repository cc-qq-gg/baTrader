"""逐标的新鲜度门禁：任何标的缺应收盘 bar 都不许交易。

背景：旧逻辑只看面板全局末根，BTC 新鲜、UNI 停两天也能通过时效检查；随后
load_panel 的 ffill 会把 UNI 的平价延续最多 6 根，动量被压平甚至变 NaN，
compute_weights 会把持仓直接剔掉——数据滞后会变成一次静默卖出。
"""

from __future__ import annotations

from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from batrader.config import load_config
from batrader.execution import live as live_mod
from batrader.execution.live import LiveEngine
from batrader.execution.state import PaperState

TOML = """
[strategy]
name = "demo"
universe = ["BTCUSDT", "ETHUSDT"]
interval = "4h"
momentum = "px_ma"
n = 10
entry = 0.01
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
paper_capital = 10000.0
paper_fee_bps = 10.0
live_max_staleness_hours = 9
live_order_timeout_seconds = 1
live_order_poll_seconds = 0.1
live_max_retries = 2
live_reconcile_tolerance_pct = 1.0
live_min_rebalance_notional = 5.0
live_fee_buffer = 0.002
"""


def _cfg(tmp_path):
    (tmp_path / "config").mkdir()
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(TOML, encoding="utf-8")
    return load_config(p)


def _panel(n: int = 60) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=n, freq="4h")
    t = np.arange(n)
    return pd.DataFrame(
        {"BTCUSDT": 100 * np.exp(0.006 * t), "ETHUSDT": 100 * np.exp(-0.001 * t)},
        index=idx,
    )


def _missing_last(panel: pd.DataFrame, symbol: str) -> pd.DataFrame:
    out = panel.copy()
    out.loc[out.index[-1], symbol] = np.nan
    return out


def _now_after(panel: pd.DataFrame, hours: float = 5.0) -> datetime:
    return (panel.index[-1] + pd.Timedelta(hours=hours)).to_pydatetime()


def _alerts(monkeypatch) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []

    def rec(cfg, *, mode=None, reason, detail="", cooldown=0):
        seen.append((reason, detail))
        return None

    monkeypatch.setattr(live_mod.hooks, "alert", rec)
    return seen


class ClockOnly:
    """只提供 server_now：用来验证新鲜度按交易所时钟判定，不看本机钟。"""

    def __init__(self, dt: datetime):
        self.dt = dt

    def server_now(self) -> datetime:
        return self.dt


def test_all_symbols_fresh_trades_normally(tmp_path, monkeypatch):
    _alerts(monkeypatch)
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = LiveEngine(cfg, exchange=None, dry_run=True)
    engine.notify_enabled = False

    res = engine.step(panel, now=_now_after(panel))

    assert not res.skipped, res.reason
    assert res.processed == 1
    assert engine.load() is not None


def test_missing_symbol_skips_whole_round(tmp_path, monkeypatch):
    alerts = _alerts(monkeypatch)
    cfg = _cfg(tmp_path)
    panel = _missing_last(_panel(), "ETHUSDT")
    engine = LiveEngine(cfg, exchange=None, dry_run=True)

    res = engine.step(panel, now=_now_after(panel))

    assert res.skipped
    assert res.reason == "symbol_not_ready:ETHUSDT"
    assert engine.load() is None, "门禁必须发生在建仓/读账户之前"
    assert any(reason == "symbol_not_ready" and "ETHUSDT" in detail for reason, detail in alerts)


def test_stale_held_symbol_does_not_force_sell(tmp_path, monkeypatch):
    _alerts(monkeypatch)
    cfg = _cfg(tmp_path)
    panel = _missing_last(_panel(), "ETHUSDT")
    engine = LiveEngine(cfg, exchange=None, dry_run=True)
    st = PaperState(cash=100.0, positions={"BTCUSDT": 1.0}, capital=10_000.0, last_bar=str(panel.index[-2]))
    engine.save(st)

    res = engine.step(panel, now=_now_after(panel))

    assert res.skipped and res.reason == "symbol_not_ready:ETHUSDT"
    kept = engine.load()
    assert kept.positions == {"BTCUSDT": 1.0}, "滞后不能变成一次静默平仓"
    assert kept.last_bar == str(panel.index[-2])


def test_expected_bar_uses_exchange_clock(tmp_path, monkeypatch):
    _alerts(monkeypatch)
    cfg = _cfg(tmp_path)
    panel = _panel()

    # 本机时间无关：交易所时钟说还差一根，就必须等
    late = LiveEngine(cfg, exchange=ClockOnly(_now_after(panel, hours=9)), dry_run=True)
    res = late.step(panel)
    assert res.skipped and res.reason == "symbol_not_ready:BTCUSDT,ETHUSDT"

    # 交易所时钟说末根已收盘，才放行
    ok = LiveEngine(cfg, exchange=ClockOnly(_now_after(panel, hours=5)), dry_run=True)
    assert not ok.step(panel).skipped
