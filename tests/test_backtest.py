from __future__ import annotations

import pandas as pd
import pytest

from batrader.config import StrategyConfig
from batrader.strategy import backtest as bt


@pytest.fixture
def cfg() -> StrategyConfig:
    return StrategyConfig(
        name="t",
        universe=["A", "B"],
        interval="4h",
        momentum="px_ma",
        n=2,
        entry=0.05,
        exit=0.0,
        top_k=1,
        cost_bps=10.0,
        cost_bps_stress=20.0,
        start="2024-01-01",
        oos_start="2024-01-01 12:00",
    )


def _panel() -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=5, freq="4h")
    return pd.DataFrame(
        {"A": [100.0, 110.0, 121.0, 121.0, 121.0], "B": [100.0, 100.0, 100.0, 100.0, 100.0]},
        index=idx,
    )


def _weights(idx) -> pd.DataFrame:
    return pd.DataFrame(
        {"A": [1.0, 0.0, 0.0, 0.0, 0.0], "B": [0.0, 0.0, 1.0, 1.0, 0.0]},
        index=idx,
    )


def test_signal_applies_to_next_bar_and_cost(monkeypatch, cfg):
    panel = _panel()
    monkeypatch.setattr(bt, "compute_weights", lambda *a, **k: _weights(panel.index))
    r = bt.run_backtest(panel, cfg, cost_bps=10.0)
    nav = r.nav
    # 第 0 根入场收费 10bp，无收益
    assert nav.iloc[0] == pytest.approx(0.999)
    # 第 1 根吃到 A 的 +10%，同时因清仓再收费 10bp
    assert nav.iloc[1] == pytest.approx(0.999 * 1.10 * 0.999)
    assert r.metrics["total"] == pytest.approx(nav.iloc[-1] - 1)
    assert r.metrics["wealth"] == pytest.approx(nav.iloc[-1])
    assert r.metrics["switches"] == 4  # 0→A, A→现金, 现金→B, B→现金


def test_zero_cost_nav_equals_gross(monkeypatch, cfg):
    panel = _panel()
    monkeypatch.setattr(bt, "compute_weights", lambda *a, **k: _weights(panel.index))
    r = bt.run_backtest(panel, cfg, cost_bps=0.0)
    assert r.nav.iloc[-1] == pytest.approx(1.10)


def test_higher_cost_lower_nav(monkeypatch, cfg):
    panel = _panel()
    monkeypatch.setattr(bt, "compute_weights", lambda *a, **k: _weights(panel.index))
    low = bt.run_backtest(panel, cfg, cost_bps=7.5).nav.iloc[-1]
    high = bt.run_backtest(panel, cfg, cost_bps=20.0).nav.iloc[-1]
    assert high < low < 1.10


def test_episodes_and_trade_stats(monkeypatch, cfg):
    panel = _panel()
    monkeypatch.setattr(bt, "compute_weights", lambda *a, **k: _weights(panel.index))
    r = bt.run_backtest(panel, cfg, cost_bps=0.0)
    eps = [e for e in r.episodes if not e["open"]]
    assert len(eps) == 2
    assert eps[0]["symbol"] == "A"
    assert eps[0]["return"] == pytest.approx(0.10)
    assert r.trade_stats["count"] == 2
    assert r.trade_stats["win_rate"] == pytest.approx(0.5)


def test_weight_shift_avoids_lookahead(monkeypatch, cfg):
    """若权重在 bar 0 就生效，第一根就会产生收益；引擎必须从下一根才开始。"""
    panel = _panel()
    monkeypatch.setattr(bt, "compute_weights", lambda *a, **k: _weights(panel.index))
    r = bt.run_backtest(panel, cfg, cost_bps=0.0)
    assert r.nav.iloc[0] == pytest.approx(1.0)  # bar0 无收益
    assert r.nav.iloc[1] == pytest.approx(1.10)


def test_bars_per_year_covers_six_hour_and_derived():
    assert bt.BARS_PER_YEAR["6h"] == 4 * 365
    assert bt.BARS_PER_YEAR["8h"] == 3 * 365
    assert bt.BARS_PER_YEAR["12h"] == 2 * 365
    assert bt.BARS_PER_YEAR["4h"] == 6 * 365
