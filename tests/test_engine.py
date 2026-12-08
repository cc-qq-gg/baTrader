from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from batrader.config import load_config
from batrader.execution.engine import PaperEngine
from batrader.logging_setup import AuditLog
from batrader.strategy.backtest import run_backtest

TOML = """
[strategy]
name = "demo"
universe = ["BTCUSDT", "ETHUSDT"]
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
paper_capital = 10000.0
paper_fee_bps = 10.0
paper_slippage_bps = 0.0
catchup_limit = 2000
"""


def _cfg(tmp_path):
    (tmp_path / "config").mkdir()
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(TOML, encoding="utf-8")
    return load_config(p)


def _panel(n: int = 300) -> pd.DataFrame:
    idx = pd.date_range("2020-01-01", periods=n, freq="4h")
    t = np.arange(n)
    a = 100 * np.exp(0.001 * t + 0.08 * np.sin(t / 5))
    b = 100 * np.exp(0.001 * t + 0.08 * np.cos(t / 7))
    return pd.DataFrame({"BTCUSDT": a, "ETHUSDT": b}, index=idx)


def test_replay_matches_backtest(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = PaperEngine(cfg)
    res = engine.replay(panel)

    bt = run_backtest(panel, cfg.strategy, cost_bps=cfg.strategy.cost_bps)
    expected = bt.nav.iloc[-1] * cfg.execution.paper_capital
    # 纸面按成交额逐笔收费，与回测 Σ|Δw| 口径存在二阶差异，容差 1e-4
    assert res.equity == pytest.approx(expected, rel=1e-4)
    assert res.processed == len(panel)
    assert res.fills


def test_replay_tracks_avg_cost(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = PaperEngine(cfg)
    engine.replay(panel)

    st = engine.load()
    assert st.positions
    held = next(iter(st.positions))
    cost = st.avg_cost.get(held)
    assert cost is not None and cost > 0
    assert panel[held].min() <= cost <= panel[held].max(), "成本价应落在该标的历史价格区间内"


def test_idempotent_step(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = PaperEngine(cfg)
    first = engine.step(panel, check_staleness=False)
    assert first.processed == 1
    st1 = engine.load()
    second = engine.step(panel, check_staleness=False)
    assert second.processed == 0
    st2 = engine.load()
    assert st2.trades == st1.trades
    assert st2.last_bar == st1.last_bar


def test_bootstrap_latest_skips_history(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel(100)
    engine = PaperEngine(cfg)
    res = engine.step(panel, check_staleness=False)
    st = engine.load()
    assert res.processed == 1
    assert st.last_bar == str(panel.index[-1])


def test_stale_data_blocks(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = PaperEngine(cfg)
    res = engine.step(panel)  # 2020 的数据相对当前必然陈旧
    assert res.skipped
    assert res.reason.startswith("stale_data")


def test_kill_switch_blocks(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = PaperEngine(cfg)
    engine.replay(panel)
    kill = tmp_path / "data" / "state" / "KILL"
    kill.write_text(json.dumps({"reason": "test"}), encoding="utf-8")
    res = engine.step(panel, check_staleness=False)
    assert res.skipped
    assert res.reason.startswith("kill_switch")


def test_replay_writes_journal_and_last_target(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = PaperEngine(cfg)
    engine.replay(panel)
    st = engine.load()
    assert st.trades > 0
    assert isinstance(st.last_target, list)
    j = tmp_path / "data" / "state" / "journal.jsonl"
    rows = [json.loads(x) for x in j.read_text(encoding="utf-8").splitlines()]
    assert rows and all("order_id" in r and r["side"] in ("buy", "sell") for r in rows)
    assert st.fees_paid > 0


def test_reset_then_step_only_latest(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = PaperEngine(cfg)
    engine.replay(panel)
    engine.reset()
    res = engine.step(panel, check_staleness=False)
    assert res.processed == 1
    st = engine.load()
    assert st.trades in (0, 1)  # 只可能对最新一根做一次调仓
    assert st.cash <= cfg.execution.paper_capital
    assert st.last_bar == str(panel.index[-1])


def test_replay_is_deterministic(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    e1 = PaperEngine(cfg)
    e1.replay(panel)
    s1 = e1.load()
    e2 = PaperEngine(cfg)
    e2.replay(panel)
    s2 = e2.load()
    assert s1.trades == s2.trades
    assert s1.cash == pytest.approx(s2.cash)
    assert s1.positions.keys() == s2.positions.keys()


def _audit_events(tmp_path):
    rows = []
    for f in sorted((tmp_path / "logs").glob("audit-*.jsonl")):
        rows.extend(json.loads(line) for line in f.read_text(encoding="utf-8").splitlines())
    return rows


def test_bar_snapshot_and_equity_flow_every_processed_bar(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel(120)
    engine = PaperEngine(cfg, audit=AuditLog(cfg.logging.dir))
    res = engine.replay(panel)
    assert res.processed == len(panel)

    snaps = [e for e in _audit_events(tmp_path) if e["stage"] == "signal" and e["event"] == "bar_snapshot"]
    assert len(snaps) == len(panel), "每处理一根 bar 都应落快照"
    first = snaps[0]
    assert first["bar"] == str(panel.index[0])
    assert {r["symbol"] for r in first["rows"]} == {"BTCUSDT", "ETHUSDT"}
    assert all("momentum" in r and "rank" in r and "weight" in r for r in first["rows"])
    assert first["entry"] == cfg.strategy.entry and first["top_k"] == cfg.strategy.top_k

    rows = [json.loads(x) for x in
            (tmp_path / "data" / "state" / "equity.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == len(panel), "每处理一根 bar 都应落权益流水"
    assert rows[-1]["bar"] == str(panel.index[-1])
    assert rows[-1]["equity"] == pytest.approx(res.equity)
    assert rows[-1]["cash"] >= 0 and "positions" in rows[-1] and "exposure" in rows[-1]


def test_fill_journal_has_review_fields(tmp_path):
    cfg = _cfg(tmp_path)
    engine = PaperEngine(cfg)
    engine.replay(_panel(120))

    lines = (tmp_path / "data" / "state" / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    assert lines
    rec = json.loads(lines[0])
    for key in ("ts", "signal_bar", "signal_close", "slippage_bps", "target_after", "equity_before", "equity_after"):
        assert key in rec, f"成交流水缺少复盘字段 {key}"
    assert rec["signal_close"] > 0
    assert rec["target_after"]
    assert rec["slippage_bps"] == pytest.approx(0.0)


def test_engine_load_reports_state_recovery(tmp_path):
    """从备份恢复必须能在审计日志里查到：静默恢复会把「状态可能不是最新」读成正常。"""
    cfg = _cfg(tmp_path)
    audit = AuditLog(cfg.logging.dir)
    engine = PaperEngine(cfg, audit)
    engine.replay(_panel(60))
    good = engine.load().last_bar

    engine.state_path.write_text('{"cash": 1, "posi', encoding="utf-8")
    st = engine.load()
    assert st.last_bar == good

    recovered = [r for r in _audit_events(tmp_path) if r["event"] == "state_recovered"]
    assert recovered and recovered[0]["stage"] == "execution"
    assert "paper_state.json" in recovered[0]["detail"]
