"""真实网络集成测试：默认跳过，BATRADER_NETWORK=1 时执行。

只访问 Binance 公共行情（免密钥、只读），不下真实订单。
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

import pandas as pd
import pytest

from batrader.config import load_config
from batrader.execution.exchange import BinanceExchange
from batrader.execution.live import LiveEngine

pytestmark = pytest.mark.skipif(
    os.environ.get("BATRADER_NETWORK") != "1",
    reason="真实网络测试：设置 BATRADER_NETWORK=1 后执行",
)

TOML = """
[strategy]
name = "net"
universe = ["BTCUSDT", "ETHUSDT"]
interval = "4h"
momentum = "px_ma"
n = 60
entry = 0.05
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
testnet = true
paper_capital = 10000.0
paper_fee_bps = 10.0
live_max_staleness_hours = 9
live_min_rebalance_notional = 5.0
live_fee_buffer = 0.002
"""


def _cfg(tmp_path):
    (tmp_path / "config").mkdir()
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(TOML, encoding="utf-8")
    return load_config(p)


@pytest.fixture(scope="module")
def cfg(tmp_path_factory):
    return _cfg(tmp_path_factory.mktemp("net"))


@pytest.fixture(scope="module")
def exchange(cfg):
    return BinanceExchange(cfg, dry_run=True)


def test_real_markets_and_filters(exchange):
    markets = exchange.load_markets()
    assert "BTC/USDT" in markets
    assert "ETH/USDT" in markets
    f = exchange.filters("BTCUSDT")
    assert f.step_size > 0
    assert f.min_notional > 0
    qty = exchange.quantize_qty("BTCUSDT", 0.000123456)
    assert qty >= 0
    assert exchange.to_ccxt("BTCUSDT") == "BTC/USDT"


def test_real_panel_has_closed_4h_bars(cfg, exchange):
    panel = exchange.fetch_panel(cfg.strategy.universe, limit=120)
    assert list(panel.columns) == cfg.strategy.universe
    assert len(panel) >= 100
    assert panel.index.is_monotonic_increasing
    assert not panel.index.has_duplicates
    assert panel["BTCUSDT"].notna().all()
    age = pd.Timestamp.now(tz="UTC").tz_localize(None) - panel.index[-1]
    assert age < pd.Timedelta("24h")
    # 4h 网格：相邻 bar 间隔都应是 4 小时
    gaps = panel.index.to_series().diff().dropna().unique()
    assert all(g == pd.Timedelta("4h") for g in gaps)


def test_real_dryrun_step(cfg, exchange):
    engine = LiveEngine(cfg, exchange=exchange, dry_run=True)
    result = engine.step()
    assert not result.skipped, result.reason
    st = engine.load()
    assert st is not None
    assert st.last_bar is not None
    latest = pd.Timestamp(datetime.now(timezone.utc).replace(tzinfo=None))
    assert pd.Timestamp(st.last_bar) <= latest
    # 第二次 tick 幂等：同一根 bar 不再处理
    again = engine.step()
    assert again.processed == 0
    assert again.fills == []
    assert engine.load().last_bar == st.last_bar
