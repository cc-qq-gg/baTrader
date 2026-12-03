from __future__ import annotations

import json

from batrader.execution.state import PaperState, append_journal, load_state, save_state


def test_state_roundtrip(tmp_path):
    st = PaperState(cash=123.4, capital=1000.0, last_bar="2024-01-01 00:00:00", last_target=["A"])
    st.positions = {"A": 1.5}
    st.trades = 3
    save_state(tmp_path / "s.json", st)
    back = load_state(tmp_path / "s.json")
    assert back.cash == 123.4
    assert back.positions == {"A": 1.5}
    assert back.last_bar == "2024-01-01 00:00:00"
    assert back.last_target == ["A"]
    assert back.trades == 3


def test_equity_and_weights():
    st = PaperState(cash=100.0, capital=100.0)
    st.positions = {"A": 1.0, "B": 2.0}
    prices = {"A": 100.0, "B": 50.0}
    assert st.equity(prices) == 300.0
    w = st.weights(prices)
    assert w["A"] == 100 / 300
    assert w["B"] == 100 / 300


def test_prune_dust():
    st = PaperState(cash=0.0)
    st.positions = {"A": 0.000001, "B": 1.0}
    st.prune_dust({"A": 100.0, "B": 100.0}, min_notional=0.01)
    assert "A" not in st.positions
    assert "B" in st.positions


def test_missing_state(tmp_path):
    assert load_state(tmp_path / "nope.json") is None


def test_journal_append(tmp_path):
    p = tmp_path / "j.jsonl"
    append_journal(p, {"a": 1})
    append_journal(p, {"a": 2})
    rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
    assert [r["a"] for r in rows] == [1, 2]
