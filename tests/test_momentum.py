from __future__ import annotations

import pandas as pd
import pytest

from batrader.strategy.momentum import compute_momentum, compute_weights, px_ma


def _mom(rows: dict) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(next(iter(rows.values()))), freq="4h")
    return pd.DataFrame(rows, index=idx, dtype=float)


def test_px_ma_basic():
    s = pd.Series([1, 2, 3, 4], dtype=float)
    out = px_ma(s, 2)
    assert pd.isna(out.iloc[0])
    assert out.iloc[1] == pytest.approx(2 / 1.5 - 1)
    assert out.iloc[3] == pytest.approx(4 / 3.5 - 1)


def test_entry_threshold_and_shift():
    m = _mom({"A": [0.02, 0.06, 0.03, 0.01, 0.00, -0.02], "B": [0.01, 0.01, 0.02, 0.10, 0.02, -0.03]})
    w = compute_weights(m, top_k=1, entry=0.05, exit=0.0)
    assert w["A"].tolist() == [0, 1, 1, 0, 0, 0]
    assert w["B"].tolist() == [0, 0, 0, 1, 1, 0]


def test_hold_requires_rank1():
    # A 持仓后动量仍 >0 但排名被 B 超过，必须换仓
    m = _mom({"A": [0.00, 0.08, 0.04, 0.06], "B": [0.00, 0.01, 0.09, 0.01]})
    w = compute_weights(m, top_k=1, entry=0.05, exit=0.0)
    assert w["A"].tolist() == [0, 1, 0, 1]
    assert w["B"].tolist() == [0, 0, 1, 0]


def test_exit_when_momentum_below_exit():
    m = _mom({"A": [0.00, 0.08, -0.01, 0.00], "B": [0.00, 0.00, 0.00, 0.00]})
    w = compute_weights(m, top_k=1, entry=0.05, exit=0.0)
    assert w["A"].tolist() == [0, 1, 0, 0]


def test_top_k_equal_weight_and_refill():
    m = _mom({"A": [0.06, 0.06, -0.01], "B": [0.07, 0.01, 0.02]})
    w = compute_weights(m, top_k=2, entry=0.05, exit=0.0)
    assert w.iloc[0].tolist() == [0.5, 0.5]
    assert w.iloc[1].tolist() == [0.5, 0.5]
    # A 跌破 exit 被移出，B 保留；A 不满足开仓阈值，不回补
    assert w.iloc[2].tolist() == [0.0, 1.0]


def test_nan_momentum_not_tradable():
    idx = pd.date_range("2024-01-01", periods=3, freq="4h")
    m = pd.DataFrame({"A": [float("nan"), 0.10, 0.10], "B": [0.0, 0.0, 0.0]}, index=idx)
    w = compute_weights(m, top_k=1, entry=0.05, exit=0.0)
    assert w["A"].tolist() == [0, 1, 1]


def test_compute_momentum_matches_manual():
    idx = pd.date_range("2024-01-01", periods=5, freq="4h")
    panel = pd.DataFrame({"A": [1, 2, 3, 4, 5]}, index=idx, dtype=float)
    out = compute_momentum(panel, 3)
    assert pd.isna(out["A"].iloc[1])
    assert out["A"].iloc[2] == pytest.approx(3 / 2 - 1)
    assert out["A"].iloc[4] == pytest.approx(5 / 4 - 1)
