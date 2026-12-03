from __future__ import annotations

import pytest

from batrader.execution.broker import PaperBroker


def test_buy_and_sell_math():
    b = PaperBroker(1000.0, fee_bps=10.0)
    f = b.buy("A", 1000.0, 100.0)
    assert f is not None
    assert f.fee == pytest.approx(1.0)  # 10bp = 0.1%
    assert f.qty == pytest.approx(999.0 / 100.0)
    assert b.cash == pytest.approx(0.0)

    s = b.sell("A", f.qty, 100.0)
    assert s is not None
    assert s.notional == pytest.approx(999.0)
    assert s.fee == pytest.approx(0.999)
    assert b.cash == pytest.approx(998.001)
    assert "A" not in b.positions


def test_partial_weight_keeps_cash():
    b = PaperBroker(1000.0, fee_bps=0.0)
    b.rebalance({"A": 0.5}, {"A": 100.0})
    assert b.cash == pytest.approx(500.0)
    assert b.positions["A"] * 100.0 == pytest.approx(500.0)


def test_switch_symbol_sells_then_buys():
    b = PaperBroker(1000.0, fee_bps=0.0)
    b.rebalance({"A": 1.0}, {"A": 100.0})
    b.rebalance({"B": 1.0}, {"A": 100.0, "B": 50.0})
    assert "A" not in b.positions
    assert b.positions["B"] * 50.0 == pytest.approx(1000.0)
    assert b.cash == pytest.approx(0.0)


def test_slippage_applied():
    b = PaperBroker(1000.0, fee_bps=0.0, slippage_bps=10.0)
    f = b.buy("A", 1000.0, 100.0)
    assert f.price == pytest.approx(100.1)
    assert f.qty == pytest.approx(1000.0 / 100.1)


def test_min_notional_skipped():
    b = PaperBroker(1000.0, fee_bps=10.0)
    assert b.buy("A", 0.5, 100.0) is None
    b.positions["A"] = 0.0001
    assert b.sell("A", 0.0001, 100.0) is None
    assert b.positions["A"] == pytest.approx(0.0001)


def test_equity_marks_positions():
    b = PaperBroker(500.0, fee_bps=0.0)
    b.positions = {"A": 2.0}
    assert b.equity({"A": 100.0}) == pytest.approx(700.0)
