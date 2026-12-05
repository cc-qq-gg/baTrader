"""实盘路径的发信接线：有成交只发一封成交信，风险类发简版告警，且发信故障绝不能挡住下单。

这里刻意不与 test_live.py 共用交易所替身：本文件只关心「有没有信、写的是什么」，
用一个最小 FakeExchange 直接返回 OrderResult，避免把 ccxt 取整、轮询时序拖进来。
"""

from __future__ import annotations

import json
import numpy as np
import pandas as pd
import pytest

from batrader.config import load_config
from batrader.execution.exchange import ExchangeError, MarketFilters, OrderResult
from batrader.execution.live import LiveEngine
from batrader.execution.state import PaperState
from batrader.notify import hooks, mail, outbox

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
state_dir = "data/state"
max_staleness_hours = 30

[execution]
mode = "live"
testnet = true
paper_capital = 10000.0
live_max_staleness_hours = 9
live_reconcile_tolerance_pct = 1.0
live_min_rebalance_notional = 5.0
live_fee_buffer = 0.002

[logging]
dir = "logs"
"""

SECRETS = {
    "email": {
        "smtp_server": "smtp.example.com",
        "smtp_port": 465,
        "username": "bot@example.com",
        "password": "s3cr3t-passcode",
        "receiver": "owner@example.com",
    }
}


@pytest.fixture(autouse=True)
def _hermetic(tmp_path, monkeypatch):
    """测试里不真起排空子进程：那会连 SMTP，还会让断言与队列写入赛跑。"""
    monkeypatch.setattr(mail, "load_secrets", lambda *a, **k: SECRETS)
    monkeypatch.setattr(outbox, "spawn_drain", lambda cfg: {"ok": False, "reason": "test"})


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
        btc = np.concatenate([btc, btc[-1] * np.exp(-0.06 * np.arange(1, crash + 1))])
        eth = np.concatenate([eth, eth[-1] * np.ones(crash)])
    return pd.DataFrame({"BTCUSDT": btc, "ETHUSDT": eth}, index=idx)


def _now_after(panel: pd.DataFrame, hours: float = 5.0):
    return (panel.index[-1] + pd.Timedelta(hours=hours)).to_pydatetime()


class FakeExchange:
    """只实现 LiveEngine 用到的那几个方法，成交状态由 status 直接给定。"""

    def __init__(self, panel: pd.DataFrame, *, status: str = "closed", balances_error: str | None = None):
        self.panel = panel
        self.free = {"USDT": 10000.0}
        self.total = {"USDT": 10000.0}
        self.status = status
        self.balances_error = balances_error
        self.place_error: str | None = None
        self.orders: dict[str, OrderResult] = {}

    def server_now(self):
        return self.panel.index[-1] + pd.Timedelta(hours=5)

    def balances(self):
        if self.balances_error:
            raise ExchangeError(self.balances_error)
        return dict(self.free), dict(self.total)

    def filters(self, symbol: str) -> MarketFilters:
        return MarketFilters(symbol=symbol, step_size=0.00001, min_qty=0.00001,
                             min_notional=5.0, tick_size=0.01)

    def quantize_qty(self, symbol: str, qty: float) -> float:
        return qty

    def _settle(self, res: OrderResult) -> None:
        notional = res.filled_qty * res.avg_price
        fee = notional * 0.001
        base = res.symbol.replace("USDT", "")
        res.fee_quote = fee
        if res.side == "buy":
            self.free["USDT"] = self.free.get("USDT", 0.0) - notional - fee
            self.free[base] = self.free.get(base, 0.0) + res.filled_qty
        else:
            self.free["USDT"] = self.free.get("USDT", 0.0) + notional - fee
            self.free[base] = self.free.get(base, 0.0) - res.filled_qty
        self.total = dict(self.free)

    def place_and_wait(self, symbol, side, qty, cid, price_hint=None) -> OrderResult:
        if self.place_error:
            raise ExchangeError(self.place_error)
        px = float(price_hint or self.panel[symbol].iloc[-1])
        res = OrderResult(symbol=symbol, side=side, client_order_id=cid, order_id=f"o{len(self.orders) + 1}",
                          status=self.status, requested_qty=qty, filled_qty=0.0, avg_price=0.0)
        if self.status == "closed":
            res.filled_qty, res.avg_price = qty, px
            self._settle(res)
        self.orders[cid] = res
        return res

    def fetch_by_cid(self, symbol, cid):
        return {"id": self.orders[cid].order_id} if cid in self.orders else None

    def result_from_raw(self, raw, symbol, side, cid, qty):
        return self.orders[cid]


def _queued(cfg) -> list[dict]:
    paths = sorted(outbox.stage_dir(cfg, "pending").glob("*.json"))
    return [json.loads(p.read_text(encoding="utf-8")) for p in paths]


def _kinds(cfg) -> list[str]:
    return [r["kind"] for r in _queued(cfg)]


# ---------- 信号与成交 ----------

def test_live_step_queues_one_rich_trade_mail(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = LiveEngine(cfg, FakeExchange(panel))

    res = engine.step(panel, now=_now_after(panel))

    assert res.processed == 1
    records = _queued(cfg)
    assert [r["kind"] for r in records] == ["trade"], "有成交就只发成交信，信号依据写在同一封里"
    trade = records[0]
    assert "实盘" in trade["subject"] and "成交" in trade["subject"]
    assert "空仓→BTC" in trade["subject"]
    assert "结论" in trade["body"] and "依据" in trade["body"] and "参数" in trade["body"]
    assert "BTCUSDT buy" in trade["body"] and "实测" in trade["body"]


def _alt_cfg(tmp_path, text: str):
    (tmp_path / "config2").mkdir(exist_ok=True)
    p = tmp_path / "config2" / "strategy.toml"
    p.write_text(text, encoding="utf-8")
    return load_config(p)


def test_live_mail_uses_live_tag_even_when_config_says_paper(tmp_path):
    """live 命令发出的信必须标实盘，否则账户真被下单了却读成纸面演练。"""
    cfg = _alt_cfg(tmp_path, TOML.replace('mode = "live"', 'mode = "paper"'))
    panel = _panel()
    engine = LiveEngine(cfg, FakeExchange(panel))

    engine.step(panel, now=_now_after(panel))

    assert all("实盘" in r["subject"] for r in _queued(cfg))


def test_dry_run_marks_practice_tag(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = LiveEngine(cfg, exchange=None, dry_run=True)

    engine.step(panel, now=_now_after(panel))

    records = _queued(cfg)
    assert [r["kind"] for r in records] == ["trade"]
    assert all("纸面演练" in r["subject"] for r in records)
    assert "设定" in records[0]["body"], "dry-run 走纸面撮合，滑点是设定值不是实测"


def test_recovered_fill_queues_trade_mail(tmp_path):
    """断线后查回的成交也是真成交：不能只写流水不发信。"""
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = LiveEngine(cfg, FakeExchange(panel))
    st = PaperState(cash=8600.0, capital=10000.0)
    st.last_bar = str(panel.index[-2])
    st.pending_orders = [{
        "client_order_id": "bt-x", "symbol": "BTCUSDT", "side": "buy", "qty": 1.0,
        "bar": str(panel.index[-2]), "attempts": 1, "status": "open",
        "applied_filled": 0.0, "applied_fee": 0.0, "signal_close": 100.0,
        "target_after": ["BTCUSDT"],
    }]
    engine.save(st)
    engine.exchange.orders["bt-x"] = OrderResult(
        symbol="BTCUSDT", side="buy", client_order_id="bt-x", order_id="o1",
        status="closed", requested_qty=1.0, filled_qty=1.0, avg_price=142.5, fee_quote=0.1425,
    )

    assert engine._resolve_pending(st) is True

    (record,) = [r for r in _queued(cfg) if r["kind"] == "trade"]
    assert "BTCUSDT buy" in record["body"] and "1 @ 142.5" in record["body"]
    assert "按信号成交 BTC" in record["body"], "手工恢复时没有信号上下文，结论要退到成交标的"
    assert "成交" in record["subject"] and "实盘" in record["subject"]


# ---------- 风险 / 异常 ----------

def test_kill_switch_queues_alert(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = LiveEngine(cfg, FakeExchange(panel))
    engine.kill_path.parent.mkdir(parents=True, exist_ok=True)
    engine.kill_path.write_text(json.dumps({"reason": "手动停手"}), encoding="utf-8")

    res = engine.step(panel, now=_now_after(panel))

    assert res.skipped and "kill_switch" in res.reason
    (record,) = _queued(cfg)
    assert record["kind"] == "risk" and "停机" in record["subject"]
    assert "kill_switch" in record["body"] and "手动停手" in record["body"]


def test_stale_data_queues_alert_once(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = LiveEngine(cfg, FakeExchange(panel))
    now = _now_after(panel, hours=20)

    first = engine.step(panel, now=now)
    second = engine.step(panel, now=now)

    assert first.skipped and second.skipped
    records = _queued(cfg)
    assert [r["kind"] for r in records] == ["risk"], "同一故障一小时内只报一次"
    assert "数据过期" in records[0]["subject"]
    assert "stale_live_data" in records[0]["body"] and "16.0h" in records[0]["body"]


def test_reconcile_drift_queues_alert(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = LiveEngine(cfg, FakeExchange(panel))
    st = PaperState(cash=5000.0, capital=10000.0)
    st.last_bar = str(panel.index[-2])
    engine.save(st)

    res = engine.step(panel, now=_now_after(panel))

    assert res.skipped and res.reason.startswith("reconcile_drift")
    (record,) = [r for r in _queued(cfg) if r["kind"] == "risk"]
    assert "对账漂移" in record["subject"] and "reconcile_drift" in record["body"]
    assert "--sync" in record["body"]


def test_pending_order_queues_alert(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    exchange = FakeExchange(panel, status="open")
    engine = LiveEngine(cfg, exchange)

    res = engine.step(panel, now=_now_after(panel))

    assert res.skipped and res.reason == "pending_order"
    records = _queued(cfg)
    risk = next(r for r in records if r["kind"] == "risk")
    assert "实盘 告警 订单未确认 ·" in risk["subject"]
    assert "pending_order" in risk["body"] and "仍未确认" in risk["body"]
    assert sorted(r["kind"] for r in records) == ["risk", "signal"], "没成交时兜一封简版信号信"


def test_unknown_order_queues_alert(tmp_path):
    """下单超时/断线：单子可能已经在交易所活着，必须先报，再由下一轮按 cid 查回。"""
    cfg = _cfg(tmp_path)
    panel = _panel()
    exchange = FakeExchange(panel)
    exchange.place_error = "连接被重置"
    engine = LiveEngine(cfg, exchange)

    res = engine.step(panel, now=_now_after(panel))

    assert res.skipped and res.reason == "pending_order"
    subjects = [r["subject"] for r in _queued(cfg) if r["kind"] == "risk"]
    assert any("下单结果未知" in s for s in subjects)
    assert any("order_unknown" in r["body"] and "连接被重置" in r["body"] for r in _queued(cfg))


def test_rejected_order_queues_alert(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    exchange = FakeExchange(panel, status="rejected")
    engine = LiveEngine(cfg, exchange)

    engine.step(panel, now=_now_after(panel))

    bodies = [r["body"] for r in _queued(cfg) if r["kind"] == "risk"]
    subjects = [r["subject"] for r in _queued(cfg) if r["kind"] == "risk"]
    assert any("订单被拒" in s for s in subjects)
    assert any("order_rejected" in b and "BTCUSDT buy" in b for b in bodies)
    assert "trade" not in _kinds(cfg), "没成交就不该有成交信"


def test_account_error_queues_alert(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = LiveEngine(cfg, FakeExchange(panel, balances_error="余额接口 502"))

    res = engine.step(panel, now=_now_after(panel))

    assert res.skipped and res.reason == "exchange_account_error"
    (record,) = [r for r in _queued(cfg) if r["kind"] == "risk"]
    assert "余额接口异常" in record["subject"]
    assert "exchange_account_error" in record["body"] and "502" in record["body"]


# ---------- 旁路纪律 ----------

def test_notify_failure_never_breaks_live_orders(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    panel = _panel()
    exchange = FakeExchange(panel)
    engine = LiveEngine(cfg, exchange)

    def boom(*a, **kw):
        raise RuntimeError("队列写不下")

    monkeypatch.setattr(outbox, "enqueue", boom)
    res = engine.step(panel, now=_now_after(panel))

    assert res.processed == 1
    assert len(exchange.orders) == 1
    st = engine.load()
    assert st.last_bar == str(panel.index[-1]) and st.positions.get("BTCUSDT", 0) > 0


def test_disabled_notify_stays_silent(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = LiveEngine(cfg, FakeExchange(panel))
    engine.notify_enabled = False

    engine.step(panel, now=_now_after(panel))

    assert _queued(cfg) == []


def test_alert_cooldown_shared_with_engine_alerts(tmp_path):
    """引擎与调度器可能对同一 reason 各报一次：冷却键是 reason，队列里只能留一封。"""
    cfg = _cfg(tmp_path)
    panel = _panel()
    engine = LiveEngine(cfg, FakeExchange(panel))
    now = _now_after(panel, hours=20)
    engine.step(panel, now=now)

    hooks.alert(cfg, mode="live", reason="stale_live_data", detail="调度器补报")

    assert _kinds(cfg) == ["risk"]
