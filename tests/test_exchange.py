from __future__ import annotations

import pandas as pd
import pytest

from batrader.config import load_config
from batrader.execution.exchange import (
    BinanceExchange,
    ExchangeError,
    MarketFilters,
    OrderRejected,
    OrderStatusUnknown,
    client_order_id,
    floor_to_step,
    round_to_tick,
)

TOML = """
[strategy]
name = "demo"
universe = ["BTCUSDT"]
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

[execution]
mode = "live"
live_order_timeout_seconds = 1
live_order_poll_seconds = 0.1
live_max_retries = 2
"""

MARKET = {
    "limits": {
        "amount": {"min": 0.0001, "step": 0.0001},
        "cost": {"min": 5.0},
        "price": {"min": 0.01},
    },
    "precision": {"amount": 4, "price": 2},
}


def _cfg(tmp_path):
    (tmp_path / "config").mkdir()
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(TOML, encoding="utf-8")
    return load_config(p)


class FakeClient:
    def __init__(self, price: float = 100.0):
        self.price = price
        self.created: list[dict] = []
        self.polls = 0

    def load_markets(self):
        return {"BTC/USDT": MARKET}

    def fetch_ohlcv(self, symbol, timeframe, limit=None):
        return [[1704067200000, 100, 101, 99, self.price, 10]]

    def fetch_balance(self):
        return {"free": {"USDT": 1000.0}, "total": {"USDT": 1000.0}}

    def create_order(self, symbol, type_, side, amount, price=None, params=None):
        order = {
            "id": f"o{len(self.created) + 1}",
            "clientOrderId": (params or {}).get("newClientOrderId"),
            "status": "closed",
            "filled": amount,
            "average": self.price,
            "cost": amount * self.price,
            "fee": {"cost": amount * self.price * 0.001, "currency": "USDT"},
        }
        self.created.append(order)
        return order

    def fetch_order(self, oid, symbol, params=None):
        return self.created[-1]


def test_market_filters_from_ccxt_market():
    f = MarketFilters.from_market("BTCUSDT", MARKET)
    assert f.step_size == pytest.approx(0.0001)
    assert f.min_qty == pytest.approx(0.0001)
    assert f.min_notional == pytest.approx(5.0)
    assert f.tick_size == pytest.approx(0.01)


def test_floor_and_tick_rounding():
    assert floor_to_step(0.00199, 0.0001) == pytest.approx(0.0019)
    assert floor_to_step(1.0, 0.0) == 1.0
    assert round_to_tick(100.019, 0.01) == pytest.approx(100.02)


def test_client_order_id_is_deterministic_and_compact():
    a = client_order_id("2024-01-01 00:00:00", "BTCUSDT", "buy")
    b = client_order_id("2024-01-01 00:00:00", "BTCUSDT", "buy")
    c = client_order_id("2024-01-01 04:00:00", "BTCUSDT", "buy")
    assert a == b
    assert a != c
    assert len(a) <= 36
    assert all(ch.isalnum() or ch in "-_.:" for ch in a)


def test_place_and_wait_fills_and_converts_fee(tmp_path):
    cfg = _cfg(tmp_path)
    client = FakeClient()
    ex = BinanceExchange(cfg, client=client, sleep=lambda _: None)
    res = ex.place_and_wait("BTCUSDT", "buy", 0.12345, "bt-test", price_hint=100.0)
    assert res.done
    assert res.filled_qty == pytest.approx(0.1234)  # 按 step 向下取整
    assert res.avg_price == pytest.approx(100.0)
    assert res.fee_quote == pytest.approx(0.1234 * 100 * 0.001)
    assert client.created[-1]["clientOrderId"] == "bt-test"


def test_fee_in_base_currency_is_converted(tmp_path):
    cfg = _cfg(tmp_path)

    class BaseFeeClient(FakeClient):
        def create_order(self, symbol, type_, side, amount, price=None, params=None):
            return {
                "id": "o1", "clientOrderId": "cid", "status": "closed",
                "filled": amount, "average": 50.0, "cost": amount * 50.0,
                "fee": {"cost": amount * 0.001, "currency": "BTC"},
            }

    ex = BinanceExchange(cfg, client=BaseFeeClient(), sleep=lambda _: None)
    res = ex.place_and_wait("BTCUSDT", "buy", 0.001, "cid", price_hint=50.0)
    assert res.fee_quote == pytest.approx(0.001 * 0.001 * 50.0)


def test_place_and_wait_polls_until_filled(tmp_path):
    cfg = _cfg(tmp_path)

    class PartialClient(FakeClient):
        def create_order(self, *a, **kw):
            order = super().create_order(*a, **kw)
            order.update({"status": "open", "filled": 0.0})
            self.open_order = order
            return order

        def fetch_order(self, oid, symbol, params=None):
            self.polls += 1
            if self.polls == 1:
                return {**self.open_order, "status": "open", "filled": 0.0}
            return {**self.open_order, "status": "closed", "filled": self.open_order["filled"] or 0.5,
                    "average": 100.0, "cost": 50.0}

    client = PartialClient()
    ex = BinanceExchange(cfg, client=client, sleep=lambda _: None)
    res = ex.place_and_wait("BTCUSDT", "buy", 0.5, "cid", price_hint=100.0)
    assert res.done
    assert res.filled_qty == pytest.approx(0.5)
    assert client.polls == 2


def test_place_and_wait_times_out_open(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    clock = {"t": 0.0}
    monkeypatch.setattr("batrader.execution.exchange.time.monotonic", lambda: clock["t"])

    class NeverFill(FakeClient):
        def create_order(self, *a, **kw):
            order = super().create_order(*a, **kw)
            order.update({"status": "open", "filled": 0.0})
            self.open_order = order
            return order

        def fetch_order(self, oid, symbol, params=None):
            return self.open_order

    ex = BinanceExchange(cfg, client=NeverFill(), sleep=lambda s: clock.update(t=clock["t"] + s))
    res = ex.place_and_wait("BTCUSDT", "buy", 0.5, "cid", price_hint=100.0)
    assert not res.done and not res.failed
    assert res.status == "open"


def test_missing_symbol_raises(tmp_path):
    cfg = _cfg(tmp_path)
    ex = BinanceExchange(cfg, client=FakeClient(), sleep=lambda _: None)
    with pytest.raises(ExchangeError):
        ex.filters("ETHUSDT")


def test_fetch_panel_uses_config_symbols(tmp_path):
    cfg = _cfg(tmp_path)
    ex = BinanceExchange(cfg, client=FakeClient(price=123.0), sleep=lambda _: None)
    panel = ex.fetch_panel(["BTCUSDT"])
    assert list(panel.columns) == ["BTCUSDT"]
    assert panel.iloc[-1, 0] == pytest.approx(123.0)
    assert isinstance(panel.index, pd.DatetimeIndex)


# ---------- 待确认订单的查回通道 ----------


def test_fetch_by_cid_sends_orig_client_order_id(tmp_path):
    """ccxt 只有 params 带 origClientOrderId 时才按客户单号查；只传 id 会变成 orderId。"""

    class Recorder(FakeClient):
        def __init__(self):
            super().__init__()
            self.calls: list[dict] = []

        def fetch_order(self, oid, symbol, params=None):
            self.calls.append({"id": oid, "symbol": symbol, "params": dict(params or {})})
            return {"id": "o1", "clientOrderId": oid, "status": "closed",
                    "filled": 1.0, "average": 100.0, "cost": 100.0}

    client = Recorder()
    ex = BinanceExchange(cfg := _cfg(tmp_path), client=client, sleep=lambda _: None)
    assert ex.fetch_by_cid("BTCUSDT", "bt-abc") is not None
    assert client.calls == [{"id": "bt-abc", "symbol": "BTC/USDT",
                             "params": {"origClientOrderId": "bt-abc"}}]


def test_fetch_by_cid_returns_none_only_when_order_absent(tmp_path):
    class Absent(FakeClient):
        def fetch_order(self, oid, symbol, params=None):
            raise RuntimeError('binance {"code":-2013,"msg":"Order does not exist."}')

    cfg = _cfg(tmp_path)
    ex = BinanceExchange(cfg, client=Absent(), sleep=lambda _: None)
    assert ex.fetch_by_cid("BTCUSDT", "bt-abc") is None


def test_fetch_by_cid_raises_when_query_itself_fails(tmp_path):
    """查询失败不能当成「没有这笔单」，否则未知单会被漏掉。"""

    class Broken(FakeClient):
        def fetch_order(self, oid, symbol, params=None):
            raise RuntimeError('binance {"code":-1001,"msg":"Internal error."}')

    cfg = _cfg(tmp_path)
    ex = BinanceExchange(cfg, client=Broken(), sleep=lambda _: None)
    with pytest.raises(OrderStatusUnknown):
        ex.fetch_by_cid("BTCUSDT", "bt-abc")


def test_duplicate_client_order_id_is_recovered_not_failed(tmp_path):
    """-2010 Duplicate order sent. 说明原单还挂着，应当查回而不是当失败重下。"""

    class Duplicate(FakeClient):
        def create_order(self, *a, **kw):
            raise RuntimeError('binance {"code":-2010,"msg":"Duplicate order sent."}')

        def fetch_order(self, oid, symbol, params=None):
            return {"id": "o9", "clientOrderId": oid, "status": "closed",
                    "filled": 1.0, "average": 100.0, "cost": 100.0}

    cfg = _cfg(tmp_path)
    ex = BinanceExchange(cfg, client=Duplicate(), sleep=lambda _: None)
    res = ex.place_and_wait("BTCUSDT", "buy", 1.0, "bt-dup", price_hint=100.0)
    assert res.done and res.order_id == "o9"


def test_definite_rejection_is_not_retried(tmp_path):
    """-2010 余额不足属于确定失败：不重试，也不能当结果未知。"""

    class Insufficient(FakeClient):
        def __init__(self):
            super().__init__()
            self.creates = 0

        def create_order(self, *a, **kw):
            self.creates += 1
            raise RuntimeError(
                'binance {"code":-2010,"msg":"Account has insufficient balance for requested action."}'
            )

        def fetch_order(self, oid, symbol, params=None):
            raise RuntimeError('binance {"code":-2013,"msg":"Order does not exist."}')

    cfg = _cfg(tmp_path)
    client = Insufficient()
    ex = BinanceExchange(cfg, client=client, sleep=lambda _: None)
    with pytest.raises(OrderRejected):
        ex.place_and_wait("BTCUSDT", "buy", 1.0, "bt-x", price_hint=100.0)
    assert client.creates == 1


def test_unknown_execution_status_is_raised_after_retries(tmp_path):
    """-1007 官方写 execution status unknown：重试完只能上报未知。"""

    class Timeout(FakeClient):
        def __init__(self):
            super().__init__()
            self.creates = 0

        def create_order(self, *a, **kw):
            self.creates += 1
            raise RuntimeError(
                'binance {"code":-1007,"msg":"Timeout waiting for response from backend '
                'server. Send status unknown; execution status unknown."}'
            )

        def fetch_order(self, oid, symbol, params=None):
            raise RuntimeError('binance {"code":-2013,"msg":"Order does not exist."}')

    cfg = _cfg(tmp_path)
    client = Timeout()
    ex = BinanceExchange(cfg, client=client, sleep=lambda _: None)
    with pytest.raises(OrderStatusUnknown):
        ex.place_and_wait("BTCUSDT", "buy", 1.0, "bt-x", price_hint=100.0)
    assert client.creates == cfg.execution.live_max_retries
