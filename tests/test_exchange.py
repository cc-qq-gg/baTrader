from __future__ import annotations

import pandas as pd
import pytest

from batrader.config import load_config
from batrader.execution.exchange import (
    BinanceExchange,
    ExchangeError,
    MarketFilters,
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

    def fetch_order(self, oid, symbol):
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

        def fetch_order(self, oid, symbol):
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

        def fetch_order(self, oid, symbol):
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
