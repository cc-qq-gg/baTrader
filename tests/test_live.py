from __future__ import annotations

import json
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from batrader.config import load_config
from batrader.data.store import COLUMNS, atomic_write_csv
from batrader.execution.live import LiveEngine
from batrader.execution.state import PaperState, load_state
from batrader.logging_setup import AuditLog, tail_audit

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

MARKETS = {
    "BTC/USDT": {
        "limits": {"amount": {"min": 0.00001, "step": 0.00001}, "cost": {"min": 5.0}, "price": {"min": 0.01}},
        "precision": {"amount": 5, "price": 2},
    },
    "ETH/USDT": {
        "limits": {"amount": {"min": 0.0001, "step": 0.0001}, "cost": {"min": 5.0}, "price": {"min": 0.01}},
        "precision": {"amount": 4, "price": 2},
    },
}


def _cfg(tmp_path):
    (tmp_path / "config").mkdir()
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(TOML, encoding="utf-8")
    return load_config(p)


def _panel(n: int = 60, crash: int = 0) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=n + crash, freq="4h")
    t = np.arange(n)
    btc = 100 * np.exp(0.006 * t)
    eth = 100 * np.exp(-0.001 * t)
    if crash:
        tail = btc[-1] * np.exp(-0.06 * np.arange(1, crash + 1))
        btc = np.concatenate([btc, tail])
        eth = np.concatenate([eth, eth[-1] * np.ones(crash)])
    return pd.DataFrame({"BTCUSDT": btc, "ETHUSDT": eth}, index=idx)


class FakeClient:
    def __init__(self, panel: pd.DataFrame, delayed: bool = False, partial: bool = False):
        self.panel = panel
        self.free = {"USDT": 10000.0}
        self.total = {"USDT": 10000.0}
        self.created: list[dict] = []
        self.orders: dict[str, dict] = {}
        self.delayed = delayed
        self.partial = partial
        self.release = False
        self.release_polls = 0
        self.server_time: pd.Timestamp | None = None

    def _sym(self, ccxt_symbol: str) -> str:
        return ccxt_symbol.replace("/", "")

    def fetch_time(self):
        if self.server_time is None:
            raise RuntimeError("no server time")
        return int(self.server_time.timestamp() * 1000)

    def load_markets(self):
        return MARKETS

    def fetch_ohlcv(self, symbol, timeframe, limit=None):
        series = self.panel[self._sym(symbol)]
        if limit:
            series = series.iloc[-limit:]
        rows = []
        for ts, px in series.items():
            ms = int(ts.timestamp() * 1000)
            rows.append([ms, px, px, px, px, 1.0])
        return rows

    def fetch_balance(self):
        return {"free": dict(self.free), "total": dict(self.total)}

    def _last_price(self, symbol: str) -> float:
        return float(self.panel[self._sym(symbol)].iloc[-1])

    def _apply(self, order: dict, amount: float, close: bool) -> None:
        base = order["_ccxt"].split("/")[0]
        px = self._last_price(order["_ccxt"])
        notional = amount * px
        fee = notional * 0.001
        if order["side"] == "buy":
            self.free["USDT"] = self.free.get("USDT", 0.0) - notional - fee
            self.free[base] = self.free.get(base, 0.0) + amount
        else:
            self.free["USDT"] = self.free.get("USDT", 0.0) + notional - fee
            self.free[base] = self.free.get(base, 0.0) - amount
        self.total = dict(self.free)
        order["filled"] = order.get("filled", 0.0) + amount
        order["_fee_total"] = order.get("_fee_total", 0.0) + fee
        order.update(
            status="closed" if close else "open",
            average=px,
            cost=order["filled"] * px,
            fee={"cost": order["_fee_total"], "currency": "USDT"},
        )

    def create_order(self, symbol, type_, side, amount, price=None, params=None):
        cid = (params or {}).get("newClientOrderId")
        oid = f"o{len(self.created) + 1}"
        order = {
            "id": oid, "clientOrderId": cid, "status": "open", "filled": 0.0,
            "average": 0.0, "cost": 0.0, "side": side, "_ccxt": symbol, "_amount": amount,
        }
        self.created.append(order)
        self.orders[oid] = order
        self.orders[cid] = order
        if self.partial:
            self._apply(order, amount * 0.4, close=False)
        elif not self.delayed:
            self._apply(order, amount, close=True)
        return {k: v for k, v in order.items() if k != "_ccxt"}

    def fetch_order(self, oid, symbol, params=None):
        order = self.orders.get(oid)
        if order is None:
            raise RuntimeError("order not found")
        if order["status"] != "closed" and self.release:
            remaining = order["_amount"] - order["filled"]
            if remaining > 0:
                self._apply(order, remaining, close=True)
            else:
                order["status"] = "closed"
        return {k: v for k, v in order.items() if k != "_ccxt"}


def _seed_local(cfg, panel: pd.DataFrame) -> None:
    for symbol in panel.columns:
        df = pd.DataFrame(
            {
                "candle_begin_time": panel.index,
                "open": panel[symbol].to_numpy(),
                "high": panel[symbol].to_numpy(),
                "low": panel[symbol].to_numpy(),
                "close": panel[symbol].to_numpy(),
                "volume": 1.0,
            }
        )[COLUMNS]
        atomic_write_csv(df, cfg.data.klines_path(symbol))


def _engine(cfg, client, *, delayed=False, monkeyclock=None, audit=None):
    from batrader.execution.exchange import BinanceExchange

    client.delayed = delayed
    sleep = (lambda s: monkeyclock.update(t=monkeyclock["t"] + s)) if monkeyclock else (lambda _: None)
    ex = BinanceExchange(cfg, client=client, sleep=sleep)
    return LiveEngine(cfg, ex, audit)


def _now_after(panel: pd.DataFrame, hours: float = 5.0):
    return (panel.index[-1] + pd.Timedelta(hours=hours)).to_pydatetime()


def test_live_buys_on_latest_signal_and_syncs_balance(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    engine = _engine(cfg, client)

    res = engine.step(panel, now=_now_after(panel))
    assert not res.skipped
    assert res.processed == 1
    assert len(client.created) == 1
    assert client.created[0]["side"] == "buy"
    st = engine.load()
    assert st.last_bar == str(panel.index[-1])
    assert st.positions.get("BTCUSDT", 0) > 0
    assert 0 <= st.cash < 200
    assert st.trades == 1
    journal = (tmp_path / "data" / "state" / "live_journal.jsonl").read_text(encoding="utf-8")
    rec = json.loads(journal.splitlines()[0])
    assert rec["client_order_id"] and rec["side"] == "buy"


def test_live_records_avg_cost_on_fill(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    engine = _engine(cfg, client)

    engine.step(panel, now=_now_after(panel))

    st = engine.load()
    assert st.positions.get("BTCUSDT", 0) > 0
    assert st.avg_cost["BTCUSDT"] == pytest.approx(float(panel["BTCUSDT"].iloc[-1]), rel=1e-9)


def test_live_clears_avg_cost_on_full_exit(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    engine = _engine(cfg, client)
    engine.step(panel, now=_now_after(panel))
    assert engine.load().avg_cost.get("BTCUSDT", 0) > 0

    crashed = _panel(crash=6)
    engine.step(crashed, now=_now_after(crashed))

    st = engine.load()
    assert st.positions == {}
    assert "BTCUSDT" not in st.avg_cost


def test_dry_run_tracks_avg_cost(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = LiveEngine(cfg, exchange=None, dry_run=True)

    engine.step(panel, now=_now_after(panel))

    st = load_state(tmp_path / "data" / "state" / "live_state.dryrun.json")
    assert st is not None
    assert st.avg_cost.get("BTCUSDT", 0) > 0


def test_live_second_tick_is_idempotent(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    engine = _engine(cfg, client)
    now = _now_after(panel)
    engine.step(panel, now=now)
    res = engine.step(panel, now=now)
    assert res.processed == 0
    assert len(client.created) == 1


def test_live_exits_to_cash_when_momentum_breaks(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    engine = _engine(cfg, client)
    engine.step(panel, now=_now_after(panel))
    assert engine.load().positions

    crashed = _panel(crash=6)
    res = engine.step(crashed, now=_now_after(crashed))
    assert res.processed == 1
    assert client.created[-1]["side"] == "sell"
    st = engine.load()
    assert st.positions == {}
    assert st.last_bar == str(crashed.index[-1])


def test_pending_order_blocks_then_recovers_without_duplicate(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel, delayed=True)
    clock = {"t": 0.0}
    monkeypatch.setattr("batrader.execution.exchange.time.monotonic", lambda: clock["t"])
    engine = _engine(cfg, client, delayed=True, monkeyclock=clock)
    now = _now_after(panel)

    first = engine.step(panel, now=now)
    assert first.skipped and first.reason == "pending_order"
    st = engine.load()
    assert st.last_bar == str(panel.index[-2])  # 未推进
    assert len(st.pending_orders) == 1
    assert len(client.created) == 1

    client.release = True
    second = engine.step(panel, now=now)
    assert second.processed == 1
    st = engine.load()
    assert st.last_bar == str(panel.index[-1])
    assert st.pending_orders == []
    assert len(client.created) == 1  # 恢复后不重复下单
    assert st.positions.get("BTCUSDT", 0) > 0
    journal = (tmp_path / "data" / "state" / "live_journal.jsonl").read_text(encoding="utf-8")
    assert '"recovered": true' in journal


def test_partial_fill_does_not_double_count_fees(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel, partial=True)
    clock = {"t": 0.0}
    monkeypatch.setattr("batrader.execution.exchange.time.monotonic", lambda: clock["t"])
    engine = _engine(cfg, client, monkeyclock=clock)
    now = _now_after(panel)

    first = engine.step(panel, now=now)
    assert first.skipped and first.reason == "pending_order"
    st = engine.load()
    assert st.pending_orders and st.fees_paid > 0
    partial_fee = st.fees_paid

    client.release = True
    second = engine.step(panel, now=now)
    assert second.processed == 1
    st = engine.load()
    assert st.pending_orders == []
    assert st.fees_paid > partial_fee
    filled = st.positions.get("BTCUSDT", 0.0)
    expected_fee = filled * panel["BTCUSDT"].iloc[-1] * 0.001
    assert st.fees_paid == pytest.approx(expected_fee, rel=1e-6)


def test_reconcile_drift_blocks_trading(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    engine = _engine(cfg, client)
    st = PaperState(cash=5000.0, capital=10000.0)
    st.last_bar = str(panel.index[-2])
    engine.save(st)

    res = engine.step(panel, now=_now_after(panel))
    assert res.skipped
    assert res.reason.startswith("reconcile_drift")
    assert client.created == []


def test_sync_adopts_exchange_balance(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    client.free = {"USDT": 8000.0, "BTC": 0.02}
    client.total = dict(client.free)
    engine = _engine(cfg, client)
    report = engine.sync()
    assert report["cash"] == pytest.approx(8000.0)
    assert report["positions"]["BTCUSDT"] == pytest.approx(0.02)
    assert engine.load().cash == pytest.approx(8000.0)


def test_live_stale_data_blocks(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    engine = _engine(cfg, client)
    res = engine.step(panel, now=_now_after(panel, hours=20))
    assert res.skipped
    assert res.reason.startswith("stale_live_data")


def test_unclosed_bar_is_ignored(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    engine = _engine(cfg, client)
    now = (panel.index[-1] + pd.Timedelta(hours=1)).to_pydatetime()
    res = engine.step(panel, now=now)
    assert res.processed == 1
    st = engine.load()
    assert st.last_bar == str(panel.index[-2])


def test_live_uses_exchange_clock_when_local_is_ahead(tmp_path, monkeypatch):
    """本机快于交易所：不能因为本机已过整点就把未收盘的末根 bar 当收盘。"""
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    client.server_time = panel.index[-1] + pd.Timedelta(hours=1)  # 交易所仍在末根 bar 内
    monkeypatch.setattr("batrader.execution.live._now", lambda: datetime(2026, 1, 1))
    engine = _engine(cfg, client)

    res = engine.step(panel)

    assert res.processed == 1
    assert engine.load().last_bar == str(panel.index[-2])


def test_live_accepts_closed_bar_when_local_is_behind(tmp_path, monkeypatch):
    """本机慢于交易所：交易所已收盘的 bar 不应被本机时钟漏掉。"""
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    client.server_time = panel.index[-1] + pd.Timedelta(hours=5)  # 交易所已收盘
    monkeypatch.setattr("batrader.execution.live._now", lambda: datetime(2024, 1, 1))
    engine = _engine(cfg, client)

    res = engine.step(panel)

    assert res.processed == 1
    assert engine.load().last_bar == str(panel.index[-1])


def test_live_only_processes_latest_missed_bar(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    engine = _engine(cfg, client)
    st = PaperState(cash=10000.0, capital=10000.0)
    st.last_bar = str(panel.index[-5])
    engine.save(st)

    res = engine.step(panel, now=_now_after(panel))
    assert res.processed == 1
    assert engine.load().last_bar == str(panel.index[-1])


def test_dry_run_uses_paper_broker_without_exchange(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = LiveEngine(cfg, exchange=None, dry_run=True)
    res = engine.step(panel, now=_now_after(panel))
    assert res.processed == 1
    st = load_state(tmp_path / "data" / "state" / "live_state.dryrun.json")
    assert st is not None
    assert st.trades == 1
    assert st.positions.get("BTCUSDT", 0) > 0
    assert (tmp_path / "data" / "state" / "live_journal.dryrun.jsonl").exists()


def test_kill_switch_blocks_live(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    engine = _engine(cfg, client)
    kill = tmp_path / "data" / "state" / "KILL"
    kill.parent.mkdir(parents=True, exist_ok=True)
    kill.write_text(json.dumps({"reason": "test"}), encoding="utf-8")
    res = engine.step(panel, now=_now_after(panel))
    assert res.skipped and res.reason.startswith("kill_switch")


def test_live_fetch_survives_missing_exchange_clock(tmp_path):
    """取不到交易所时钟时，丢弃最新一根即可判定收盘，不依赖本机钟（此处本机钟远落后）。"""
    cfg = _cfg(tmp_path)
    panel = _panel()
    panel.index = panel.index + pd.DateOffset(years=3)  # bar 远晚于本机钟
    client = FakeClient(panel)  # server_time=None → fetch_time 抛错
    engine = _engine(cfg, client)

    res = engine.step()

    assert res.processed == 1
    assert engine.load().last_bar == str(panel.index[-2])


def test_live_fetch_does_not_stack_drop_last_with_clock_filter(tmp_path):
    """drop-last 已经丢弃进行中 bar；再叠加时钟过滤会在钟慢时多丢一根。"""
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    client.server_time = panel.index[-1] - pd.Timedelta(hours=1)  # 交易所时钟略落后
    engine = _engine(cfg, client)

    res = engine.step()

    assert res.processed == 1
    assert engine.load().last_bar == str(panel.index[-2])


def test_live_fetch_keeps_closed_bar_covered_by_local_csv(tmp_path):
    """API 未返回当前进行中行时，本地已收盘 CSV 可补回被丢掉的最后一根。"""
    cfg = _cfg(tmp_path)
    panel = _panel()
    _seed_local(cfg, panel)
    client = FakeClient(panel)  # 模拟 API 只返回已收盘 bar
    client.server_time = panel.index[-1] + pd.Timedelta(hours=5)
    engine = _engine(cfg, client)

    res = engine.step()

    assert res.processed == 1
    assert engine.load().last_bar == str(panel.index[-1])


def _audit_events(tmp_path):
    rows = []
    for f in sorted((tmp_path / "logs").glob("audit-*.jsonl")):
        rows.extend(json.loads(line) for line in f.read_text(encoding="utf-8").splitlines())
    return rows


def test_live_logs_snapshot_submitted_and_equity_flow(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    engine = _engine(cfg, client, audit=AuditLog(cfg.logging.dir))

    engine.step(panel, now=_now_after(panel))

    events = _audit_events(tmp_path)
    snaps = [e for e in events if e["stage"] == "signal" and e["event"] == "bar_snapshot"]
    assert snaps and snaps[0]["rows"], "应记录当根 bar 的全标的动量快照"
    assert snaps[0]["bar"] == str(panel.index[-1]) and snaps[0]["rows"][0]["rank"] == 1

    submitted = [e for e in events if e["stage"] == "order" and e["event"] == "submitted"]
    fill = [e for e in events if e["stage"] == "order" and e["event"] == "fill"]
    assert submitted and fill, "下单提交与成交都应留痕"
    assert events.index(submitted[0]) < events.index(fill[0]), "submitted 应先于 fill"
    assert submitted[0]["side"] == "buy"

    rows = [json.loads(x) for x in
            (tmp_path / "data" / "state" / "equity-live.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["bar"] == str(panel.index[-1])
    assert rows[0]["equity"] > 0 and "exposure" in rows[0]


def test_live_journal_has_review_fields(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel)
    engine = _engine(cfg, client)

    engine.step(panel, now=_now_after(panel))

    rec = json.loads((tmp_path / "data" / "state" / "live_journal.jsonl")
                     .read_text(encoding="utf-8").splitlines()[0])
    for key in ("ts", "signal_bar", "signal_close", "slippage_bps", "target_after", "equity_before", "equity_after"):
        assert key in rec, f"实盘成交流水缺少复盘字段 {key}"
    assert rec["signal_close"] > 0 and rec["target_after"]


def test_dry_run_journal_and_equity_enriched(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = LiveEngine(cfg, exchange=None, dry_run=True)

    engine.step(panel, now=_now_after(panel))

    rec = json.loads((tmp_path / "data" / "state" / "live_journal.dryrun.jsonl")
                     .read_text(encoding="utf-8").splitlines()[0])
    assert rec["dry_run"] is True
    assert rec["signal_close"] > 0 and rec["target_after"]
    assert (tmp_path / "data" / "state" / "equity-live.dryrun.jsonl").exists()


def test_live_load_reports_state_recovery(tmp_path):
    """实盘状态坏了一份时从 .bak 顶上，但必须在审计日志里留痕：静默恢复读不出「账户可能不是最新」。"""
    cfg = _cfg(tmp_path)
    engine = LiveEngine(cfg, exchange=None, audit=AuditLog(cfg.logging.dir), dry_run=True)
    engine.save(PaperState(cash=500.0, positions={"BTCUSDT": 1.0}, last_bar="2024-01-02"))
    engine.save(PaperState(cash=600.0, positions={"BTCUSDT": 1.0}, last_bar="2024-01-03"))

    engine.state_path.write_text('{"cash": 600.0, "posi', encoding="utf-8")
    assert engine.load().last_bar == "2024-01-03"

    rows = tail_audit(cfg.logging.dir, limit=50)
    recovered = [r for r in rows if r["event"] == "state_recovered"]
    assert recovered, "恢复了却没记录 = 出事后无从对账"
    assert "live_state" in recovered[0]["detail"]


# ---------- 待确认订单必须有终态 ----------


def test_pending_order_expires_and_bar_advances(tmp_path, monkeypatch):
    """查不回来的单不能把引擎永久卡住：超过 deadline 就放弃并跳过该 bar。"""
    cfg = _cfg(tmp_path)
    panel = _panel()

    class Unreachable(FakeClient):
        def __init__(self, panel):
            super().__init__(panel)
            self.creates = 0

        def create_order(self, *a, **kw):
            self.creates += 1
            raise RuntimeError(
                'binance {"code":-1007,"msg":"Timeout waiting for response from backend server. '
                'Send status unknown; execution status unknown."}'
            )

        def fetch_order(self, oid, symbol, params=None):
            raise RuntimeError('binance {"code":-2013,"msg":"Order does not exist."}')

    client = Unreachable(panel)
    clock = {"t": 0.0}
    monkeypatch.setattr("batrader.execution.exchange.time.monotonic", lambda: clock["t"])
    engine = _engine(cfg, client, monkeyclock=clock, audit=AuditLog(cfg.logging.dir))
    now = _now_after(panel)

    first = engine.step(panel, now=now)
    assert first.skipped and first.reason == "pending_order"
    st = engine.load()
    assert st.last_bar == str(panel.index[-2]) and len(st.pending_orders) == 1

    second = engine.step(panel, now=now)
    st = engine.load()
    assert st.pending_orders == [], "超时后必须清掉阻塞，否则引擎永远出不来"
    assert st.last_bar == str(panel.index[-1]), "放弃后要跳过该 bar，不能原地重试"
    assert second.processed == 0

    events = _audit_events(tmp_path)
    assert [e for e in events if e["event"] == "pending_abandoned"]
    assert [e for e in events if e["event"] == "bar_abandoned"]

    attempts = client.creates
    engine.step(panel, now=now)
    assert client.creates == attempts, "跳过之后同一根 bar 不应再下单"


def test_rejected_order_skips_bar_without_pending(tmp_path):
    """确定性拒单（余额不足/参数非法）不应进待确认：进 pending 就是永久停摆。"""
    cfg = _cfg(tmp_path)
    panel = _panel()

    class Rejecting(FakeClient):
        def __init__(self, panel):
            super().__init__(panel)
            self.creates = 0

        def create_order(self, symbol, type_, side, amount, price=None, params=None):
            self.creates += 1
            raise RuntimeError(
                'binance {"code":-2010,"msg":"Account has insufficient balance for requested action."}'
            )

        def fetch_order(self, oid, symbol, params=None):
            raise RuntimeError('binance {"code":-2013,"msg":"Order does not exist."}')

    client = Rejecting(panel)
    engine = _engine(cfg, client, audit=AuditLog(cfg.logging.dir))
    now = _now_after(panel)

    res = engine.step(panel, now=now)
    st = engine.load()
    assert res.skipped and res.reason == "order_rejected"
    assert st.pending_orders == []
    assert st.last_bar == str(panel.index[-1]), "拒单要推进 bar，不能原地循环"
    assert st.last_target == [], "目标没达成就不能记成已达成"
    assert st.positions == {}

    events = _audit_events(tmp_path)
    assert [e for e in events if e["event"] == "bar_skipped"]

    attempts = client.creates
    engine.step(panel, now=now)
    assert client.creates == attempts, "跳过之后不应立刻重试同一根 bar"


def test_recovered_fill_journals_delta_not_cumulative(tmp_path, monkeypatch):
    """待确认单按增量入账：流水逐行累加，写订单累计值会让手续费与成交量重复计量。"""
    cfg = _cfg(tmp_path)
    panel = _panel()
    client = FakeClient(panel, partial=True)
    clock = {"t": 0.0}
    monkeypatch.setattr("batrader.execution.exchange.time.monotonic", lambda: clock["t"])
    engine = _engine(cfg, client, monkeyclock=clock)
    now = _now_after(panel)

    assert engine.step(panel, now=now).skipped
    client.release = True
    assert engine.step(panel, now=now).processed == 1

    st = engine.load()
    rows = [json.loads(x) for x in
            (tmp_path / "data" / "state" / "live_journal.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(r.get("recovered") for r in rows)
    total = sum(float(r.get("filled_qty") or 0.0) for r in rows)
    assert total == pytest.approx(st.positions["BTCUSDT"], rel=1e-9)
