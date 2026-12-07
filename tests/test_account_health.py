"""账户体检：有交易密钥时必须验证账户可用，异常一封邮件；没密钥只提示不发信。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from batrader.config import load_config
from batrader.execution import health
from batrader.execution.exchange import ExchangeError, MarketFilters
from batrader.execution.live import LiveEngine
from batrader.execution.state import PaperState
from batrader.notify import mail, outbox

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

[data]
klines_dir = "data/klines"
manifest_dir = "data/manifests"
backtest_dir = "data/backtest"
state_dir = "data/state"

[execution]
mode = "live"
testnet = true
quote_currency = "USDT"
live_reconcile_tolerance_pct = 1.0
live_max_clock_skew_seconds = 5
"""

SECRETS = {
    "binance": {"api_key": "AK-live-key-0123456789", "secret": "SK-live-secret-abcdefghij"},
    "email": {
        "smtp_server": "smtp.example.com", "smtp_port": 465,
        "username": "sender@example.com", "password": "authcode123456",
        "receiver": "ops@example.com",
    },
}
NO_KEY_SECRETS = {"email": SECRETS["email"]}

MARKETS = {
    "BTC/USDT": {"active": True, "status": "TRADING",
                 "limits": {"amount": {"min": 0.00001, "step": 0.00001}, "cost": {"min": 5.0},
                            "price": {"min": 0.01}}},
    "ETH/USDT": {"active": True, "status": "TRADING",
                 "limits": {"amount": {"min": 0.0001, "step": 0.0001}, "cost": {"min": 5.0},
                            "price": {"min": 0.01}}},
}

WHEN = datetime(2026, 12, 7, 9, 0, 0)
PRICES = {"BTCUSDT": 90000.0, "ETHUSDT": 3000.0}


class FakeEx:
    """只读探针替身：记录访问过哪些接口，方便断言「没密钥就不碰网络」。"""

    def __init__(self, *, free=None, total=None, balances_error=None, server_time=None,
                 markets=None, open_orders=None, orders_error=None, panel=None,
                 panel_error=None, filters_error=None):
        self.free = {"USDT": 10000.0} if free is None else free
        self.total = dict(self.free) if total is None else total
        self.balances_error = balances_error
        self.server_time = server_time
        self.markets = MARKETS if markets is None else markets
        self.open_orders_map = open_orders or {}
        self.orders_error = orders_error
        self.panel = panel
        self.panel_error = panel_error
        self.filters_error = filters_error
        self.calls: list[str] = []

    def balances(self):
        self.calls.append("balances")
        if self.balances_error:
            raise ExchangeError(self.balances_error)
        return dict(self.free), dict(self.total)

    def server_now(self):
        self.calls.append("server_now")
        if self.server_time is None:
            raise ExchangeError("fetch_time 失败: not available")
        return self.server_time

    def load_markets(self):
        self.calls.append("load_markets")
        return self.markets

    def market_active(self, symbol: str) -> bool:
        unified = f"{symbol[:-4]}/USDT" if symbol.endswith("USDT") else symbol
        market = self.load_markets().get(unified)
        if market is None:
            return False
        if "active" in market:
            return bool(market["active"])
        return str(market.get("status", "")).upper() == "TRADING"

    def filters(self, symbol):
        if self.filters_error:
            raise ExchangeError(self.filters_error)
        return MarketFilters(symbol, 0.00001, 0.00001, 5.0, 0.01)

    def open_orders(self, symbol):
        self.calls.append(f"open_orders:{symbol}")
        if self.orders_error:
            raise ExchangeError(self.orders_error)
        return list(self.open_orders_map.get(symbol, []))

    def fetch_panel(self, symbols, limit=500):
        self.calls.append("fetch_panel")
        if self.panel_error:
            raise ExchangeError(self.panel_error)
        if self.panel is None:
            raise ExchangeError("fetch_panel 失败: 无数据")
        return self.panel


def _cfg(tmp_path, monkeypatch=None, secrets=SECRETS):
    (tmp_path / "config").mkdir(exist_ok=True)
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(TOML, encoding="utf-8")
    cfg = load_config(p)
    if monkeypatch is not None:
        monkeypatch.setattr(mail, "load_secrets", lambda *a, **k: secrets)
    return cfg


def _codes(findings):
    return [f.code for f in findings]


def _findings(cfg, ex, **kwargs):
    return health.check_account(cfg, ex, **kwargs).findings


@pytest.fixture(autouse=True)
def _no_drain_subprocess(monkeypatch):
    monkeypatch.setattr(outbox, "spawn_drain", lambda cfg: {"ok": False, "reason": "test"})


# ---------- 分级与只读 ----------

def test_missing_keys_warn_only_and_touches_no_network(tmp_path):
    cfg = _cfg(tmp_path)
    ex = FakeEx()
    findings = _findings(cfg, ex, secrets=NO_KEY_SECRETS, prices=PRICES, when=WHEN)
    assert _codes(findings) == ["key_missing"]
    assert findings[0].level == "warn"
    assert ex.calls == []


def test_healthy_account_has_no_errors(tmp_path):
    cfg = _cfg(tmp_path)
    ex = FakeEx(server_time=WHEN)
    st = PaperState(cash=10000.0, capital=10000.0)
    findings = _findings(cfg, ex, secrets=SECRETS, state=st, prices=PRICES, when=WHEN)
    assert [f.code for f in findings if f.level == "error"] == []


# ---------- 接口失败分类 ----------

def test_rejected_key_is_its_own_error(tmp_path):
    cfg = _cfg(tmp_path)
    ex = FakeEx(balances_error='fetch_balance 失败: binance {"code":-2015,'
                              '"msg":"Invalid API-key, IP, or permissions for action"}')
    findings = _findings(cfg, ex, secrets=SECRETS, prices=PRICES, when=WHEN)
    assert _codes(findings) == ["key_rejected"]
    assert findings[0].level == "error"


def test_timestamp_rejection_is_separate_from_key(tmp_path):
    cfg = _cfg(tmp_path)
    ex = FakeEx(balances_error='fetch_balance 失败: binance {"code":-1022,'
                              '"msg":"Timestamp for this request is outside of the recvWindow"}')
    findings = _findings(cfg, ex, secrets=SECRETS, prices=PRICES, when=WHEN)
    assert _codes(findings) == ["timestamp_rejected"]


def test_network_failure_is_not_blamed_on_the_key(tmp_path):
    cfg = _cfg(tmp_path)
    ex = FakeEx(balances_error="fetch_balance 失败: binance Connection reset by peer")
    findings = _findings(cfg, ex, secrets=SECRETS, prices=PRICES, when=WHEN)
    assert _codes(findings) == ["endpoint_unreachable"]


def test_unclassified_failure_still_mails(tmp_path):
    cfg = _cfg(tmp_path)
    ex = FakeEx(balances_error="fetch_balance 失败: 未知错误")
    findings = _findings(cfg, ex, secrets=SECRETS, prices=PRICES, when=WHEN)
    assert _codes(findings) == ["account_unreadable"]
    assert findings[0].level == "error"


def test_credentials_missing_short_circuits_as_key_missing(tmp_path):
    cfg = _cfg(tmp_path)
    from batrader.execution.exchange import CredentialsMissing

    class NoKeys(FakeEx):
        def balances(self):
            self.calls.append("balances")
            raise CredentialsMissing("未配置 Binance 密钥")

    findings = _findings(cfg, NoKeys(), secrets=SECRETS, prices=PRICES, when=WHEN)
    assert _codes(findings) == ["key_missing"]
    assert findings[0].level == "warn"


def test_secret_material_never_reaches_the_finding_text(tmp_path):
    cfg = _cfg(tmp_path)
    ex = FakeEx(balances_error='fetch_balance 失败: key=AK-live-key-0123456789 '
                              'secret=SK-live-secret-abcdefghij -2015 Invalid API-key')
    findings = _findings(cfg, ex, secrets=SECRETS, prices=PRICES, when=WHEN)
    blob = "\n".join(f.detail for f in findings)
    assert "AK-live-key-0123456789" not in blob
    assert "SK-live-secret-abcdefghij" not in blob


# 真机抓到的两条：ccxt 的报错里带签名，且被墙时只有 URL 没有 network 字样
def test_signed_request_url_is_scrubbed_before_it_leaves(tmp_path):
    cfg = _cfg(tmp_path)
    ex = FakeEx(balances_error="fetch_balance 失败: binance GET "
                              "https://api.binance.com/sapi/v1/capital/config/getall"
                              "?timestamp=1796649952477&recvWindow=10000"
                              "&signature=8634ec23fec86c2bf661b1b45850dd0e")
    findings = _findings(cfg, ex, secrets=SECRETS, prices=PRICES, when=WHEN)
    blob = "\n".join(f.detail for f in findings)
    assert "8634ec23fec86c2bf661b1b45850dd0e" not in blob
    assert "signature=***" in blob  # 值抹掉、字段名留着，才看得懂是签名请求失败


def test_blocked_domain_classifies_as_unreachable(tmp_path):
    """本机 api.binance.com 被墙时的真实报错形态：有 URL、没有 {"code"，也没有 network 字样。"""
    cfg = _cfg(tmp_path)
    ex = FakeEx(balances_error="fetch_balance 失败: binance GET "
                              "https://api.binance.com/sapi/v1/capital/config/getall?recvWindow=10000")
    assert _codes(_findings(cfg, ex, secrets=SECRETS, prices=PRICES, when=WHEN)) == ["endpoint_unreachable"]


# ---------- 余额 / 挂单 / 交易规则 ----------

def test_negative_balance_is_error(tmp_path):
    cfg = _cfg(tmp_path)
    ex = FakeEx(free={"USDT": -3.5}, total={"USDT": -3.5})
    findings = _findings(cfg, ex, secrets=SECRETS, prices=PRICES, when=WHEN)
    assert "balance_negative" in _codes(findings)


def test_empty_account_is_warning_not_alarm(tmp_path):
    cfg = _cfg(tmp_path)
    ex = FakeEx(free={"USDT": 0.0}, total={"USDT": 0.0})
    findings = _findings(cfg, ex, secrets=SECRETS, prices=PRICES, when=WHEN)
    assert _codes(findings) == ["balance_empty", "state_missing"]
    assert all(f.level == "warn" for f in findings)


def test_open_exchange_order_is_flagged_with_client_id(tmp_path):
    cfg = _cfg(tmp_path)
    ex = FakeEx(open_orders={"BTCUSDT": [{"id": "1", "clientOrderId": "btabc123", "status": "NEW"}]})
    findings = _findings(cfg, ex, secrets=SECRETS, prices=PRICES, when=WHEN)
    stuck = [f for f in findings if f.code == "orders_stuck"]
    assert len(stuck) == 1
    assert stuck[0].level == "error"
    assert "btabc123" in stuck[0].detail


def test_unconfirmed_local_order_is_also_stuck(tmp_path):
    cfg = _cfg(tmp_path)
    st = PaperState(cash=10000.0, capital=10000.0,
                    pending_orders=[{"client_order_id": "btdeadbeef", "symbol": "BTCUSDT",
                                     "side": "buy", "qty": 0.01}])
    findings = _findings(cfg, FakeEx(server_time=WHEN), secrets=SECRETS,
                                   state=st, prices=PRICES, when=WHEN)
    assert "orders_stuck" in _codes(findings)
    assert "btdeadbeef" in next(f.detail for f in findings if f.code == "orders_stuck")


def test_open_orders_unreadable_is_warning(tmp_path):
    cfg = _cfg(tmp_path)
    findings = _findings(cfg, FakeEx(orders_error="fetch_open_orders 失败: 超时"),
                         secrets=SECRETS, state=PaperState(cash=10000.0, capital=10000.0),
                         prices=PRICES, when=WHEN)
    assert [f.code for f in findings if f.level == "error"] == []
    assert "orders_unreadable" in _codes(findings)


def test_delisted_or_halted_symbol_is_error(tmp_path):
    cfg = _cfg(tmp_path)
    markets = {"BTC/USDT": MARKETS["BTC/USDT"], "ETH/USDT": {"active": False, "status": "BREAK"}}
    findings = _findings(cfg, FakeEx(markets=markets), secrets=SECRETS,
                                    prices=PRICES, when=WHEN)
    bad = next(f for f in findings if f.code == "symbol_unavailable")
    assert bad.level == "error"
    assert "ETHUSDT" in bad.detail
    assert "BTCUSDT" not in bad.detail


def test_clock_skew_is_warning_only(tmp_path):
    cfg = _cfg(tmp_path)
    ex = FakeEx(server_time=WHEN - timedelta(seconds=40))
    findings = _findings(cfg, ex, secrets=SECRETS, prices=PRICES, when=WHEN)
    skew = [f for f in findings if f.code == "clock_skew"]
    assert len(skew) == 1
    assert skew[0].level == "warn"
    assert "40" in skew[0].detail


def test_clock_probe_failure_does_not_invent_a_skew(tmp_path):
    cfg = _cfg(tmp_path)
    findings = _findings(cfg, FakeEx(server_time=None), secrets=SECRETS,
                                    prices=PRICES, when=WHEN)
    assert "clock_skew" not in _codes(findings)


# ---------- 对账漂移 ----------

def test_equity_drift_over_tolerance_is_error(tmp_path):
    cfg = _cfg(tmp_path)
    st = PaperState(cash=9000.0, capital=10000.0)
    findings = _findings(cfg, FakeEx(server_time=WHEN), secrets=SECRETS,
                                    state=st, prices=PRICES, when=WHEN)
    drift = [f for f in findings if f.code == "account_drift"]
    assert drift[0].level == "error"
    assert "10.00" in drift[0].detail


def test_drift_within_tolerance_is_clean(tmp_path):
    cfg = _cfg(tmp_path)
    st = PaperState(cash=9950.0, capital=10000.0)
    findings = _findings(cfg, FakeEx(server_time=WHEN), secrets=SECRETS,
                                    state=st, prices=PRICES, when=WHEN)
    assert "account_drift" not in _codes(findings)


def test_missing_local_state_is_warning(tmp_path):
    cfg = _cfg(tmp_path)
    findings = _findings(cfg, FakeEx(server_time=WHEN), secrets=SECRETS,
                                    state=None, prices=PRICES, when=WHEN)
    assert _codes(findings) == ["state_missing"]


# ---------- run_account_check：一封、且只在异常时 ----------

def _pending(tmp_path):
    d = tmp_path / "data" / "state" / "outbox" / "pending"
    return sorted(d.glob("*.json")) if d.exists() else []


def _letters(tmp_path):
    rows = []
    for p in _pending(tmp_path):
        rows.append(json.loads(p.read_text(encoding="utf-8")))
    return rows


def test_run_mails_exactly_one_letter_for_all_errors(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    ex = FakeEx(free={"USDT": 8000.0}, total={"USDT": 8000.0, "BTC": 0.02}, server_time=WHEN,
                open_orders={"BTCUSDT": [{"id": "9", "clientOrderId": "btstuck", "status": "NEW"}]})
    report = health.run_account_check(cfg, secrets=SECRETS, exchange=ex, when=WHEN)
    assert report.errors and report.ok is False
    assert len(_pending(tmp_path)) == 1
    letter = _letters(tmp_path)[0]
    assert "账户体检" in letter["subject"]
    assert "测试网" in letter["subject"]
    assert "orders_stuck" in letter["body"]
    assert "权益" in letter["body"]


def test_run_stays_silent_when_ok(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    st = PaperState(cash=10000.0, capital=10000.0)
    LiveEngine(cfg).save(st)
    report = health.run_account_check(cfg, secrets=SECRETS, exchange=FakeEx(server_time=WHEN),
                                      panel=_panel(), when=WHEN)
    assert report.ok
    assert report.equity == pytest.approx(10000.0)
    assert _pending(tmp_path) == []


def test_run_without_keys_never_mails(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    ex = FakeEx()
    report = health.run_account_check(cfg, secrets=NO_KEY_SECRETS, exchange=ex, panel=_panel(),
                                      when=WHEN)
    assert _codes(report.findings) == ["key_missing"]
    assert _pending(tmp_path) == []
    assert ex.calls == []


def test_run_can_skip_the_mail_but_still_report(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    ex = FakeEx(balances_error="fetch_balance 失败: binance Connection reset by peer")
    report = health.run_account_check(cfg, secrets=SECRETS, exchange=ex, mail=False, when=WHEN)
    assert _codes(report.findings) == ["endpoint_unreachable"]
    assert report.mailed is None
    assert _pending(tmp_path) == []


def test_second_identical_check_is_throttled(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    ex = FakeEx(balances_error='fetch_balance 失败: binance {"code":-2015,"msg":"Invalid API-key"}')
    health.run_account_check(cfg, secrets=SECRETS, exchange=ex, when=WHEN)
    health.run_account_check(cfg, secrets=SECRETS, exchange=ex, when=WHEN)
    assert len(_pending(tmp_path)) == 1


def test_price_fetch_failure_is_an_error(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    LiveEngine(cfg).save(PaperState(cash=10000.0, capital=10000.0))
    ex = FakeEx(server_time=WHEN, panel_error="fetch_ohlcv 失败: 无数据")
    report = health.run_account_check(cfg, secrets=SECRETS, exchange=ex, when=WHEN, mail=False)
    assert "prices_unavailable" in _codes(report.errors)


def test_detail_text_keeps_four_lines_and_counts_the_rest(tmp_path):
    findings = [health.Finding("account_drift", "error", f"d{i}") for i in range(6)]
    text = health.detail_text(findings, limit=4)
    assert len(text.splitlines()) == 5
    assert text.splitlines()[-1].startswith("…另有")


def test_error_lines_are_readable_chinese_not_bare_codes(tmp_path):
    cfg = _cfg(tmp_path)
    ex = FakeEx(free={"USDT": 10000.0}, total={"USDT": 10000.0}, server_time=WHEN,
                open_orders={"ETHUSDT": [{"id": "3", "clientOrderId": "btx", "status": "NEW"}]})
    report = _findings(cfg, ex, secrets=SECRETS,
                       state=PaperState(cash=10000.0, capital=10000.0),
                       prices=PRICES, when=WHEN)
    text = health.detail_text(report)
    assert "未完成订单" in text
    assert "batrader" in text


def _panel(periods=30) -> pd.DataFrame:
    idx = pd.date_range("2026-11-01", periods=periods, freq="4h")
    btc = np.linspace(80000, 90000, periods)
    eth = np.linspace(2800, 3000, periods)
    return pd.DataFrame({"BTCUSDT": btc, "ETHUSDT": eth}, index=idx)
