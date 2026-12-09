"""无密钥数据模式：没有交易密钥不等于整个进程罢工，行情必须照常拉。

背景：cmd_live 原先在缺密钥时直接 ConfigError 退出，pm2 于是不停重启，
live 这个唯一的数据抓取者根本没跑，页面数据永远停在部署那天。现在的约定：
缺密钥只关掉交易，公共行情照抓；只有显式 require_keys = true 才拒绝启动。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from batrader import cli
from batrader.config import ConfigError, load_config
from batrader.execution import scheduler
from batrader.execution.exchange import ExchangeError
from batrader.execution.live import LiveEngine
from batrader.logging_setup import AuditLog
from batrader.notify import letters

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


def _cfg(tmp_path, **overrides):
    (tmp_path / "config").mkdir()
    text = TOML
    for key, value in overrides.items():
        text += f"{key} = {value}\n"
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(text, encoding="utf-8")
    return load_config(p)


def _panel(n: int = 60) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=n, freq="4h")
    t = np.arange(n)
    return pd.DataFrame(
        {"BTCUSDT": 100 * np.exp(0.006 * t), "ETHUSDT": 100 * np.exp(-0.001 * t)},
        index=idx,
    )


class FakeExchange:
    def __init__(self, panel: pd.DataFrame | None = None, error: Exception | None = None):
        self.panel = panel if panel is not None else _panel()
        self.error = error
        self.calls: list[tuple] = []

    def fetch_panel(self, symbols, limit: int = 500):
        self.calls.append(("fetch_panel", list(symbols)))
        if self.error is not None:
            raise self.error
        return self.panel

    def server_now(self):
        raise RuntimeError("no clock")


def _args(tmp_path, **overrides):
    base = dict(
        config=str(tmp_path / "config" / "strategy.toml"),
        mainnet=False,
        dry_run=False,
        reset=False,
        sync=False,
        reconcile=False,
        loop=True,
        poll=None,
        iterations=1,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_engine_data_only_fetches_but_never_touches_state(tmp_path):
    cfg = _cfg(tmp_path)
    audit = AuditLog(tmp_path / "logs")
    exchange = FakeExchange()
    engine = LiveEngine(cfg, exchange=exchange, audit=audit, dry_run=False, data_only=True)

    res = engine.step()

    assert res.skipped and res.reason == "data_only"
    assert res.fills == []
    assert exchange.calls and exchange.calls[0][0] == "fetch_panel"
    assert engine.load() is None, "数据模式不建账、不撮合"
    assert not engine.state_path.exists()
    log = next((tmp_path / "logs").glob("audit-*.jsonl")).read_text(encoding="utf-8")
    assert '"data_only"' in log


def test_engine_data_only_records_symbol_last_for_heartbeat(tmp_path):
    """数据模式不交易，但心跳仍要能说出每个标的的末根 bar，页面才好判断新鲜度。"""
    cfg = _cfg(tmp_path)
    engine = LiveEngine(cfg, exchange=FakeExchange(), audit=AuditLog(tmp_path / "logs"),
                        dry_run=False, data_only=True)

    engine.step()

    # 抓取路径按 drop-last 丢掉进行中末根，心跳应报告最后一根已收盘 bar
    last = str(_panel().index[-2])
    assert engine.symbol_last == {s: last for s in cfg.strategy.universe}


def test_engine_data_only_reports_fetch_failure(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr("batrader.execution.live.hooks.alert",
                        lambda cfg, *, mode=None, reason, detail="", cooldown=0: alerts.append((reason, detail)))
    engine = LiveEngine(cfg, exchange=FakeExchange(error=ExchangeError("boom")),
                        audit=AuditLog(tmp_path / "logs"), dry_run=False, data_only=True)

    res = engine.step()

    assert res.skipped and res.reason == "exchange_panel_error"
    assert engine.load() is None
    assert [reason for reason, _ in alerts] == ["exchange_panel_error"], "抓数失败要告警一次"


def _patch_ctx(monkeypatch, tmp_path, cfg):
    audit = AuditLog(tmp_path / "logs")
    monkeypatch.setattr(cli, "_ctx", lambda args: (cfg, SimpleNamespace(info=lambda *a: None), audit))


def test_cli_live_without_keys_enters_data_only(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    captured: dict = {}
    alerts: list[tuple[str, str]] = []

    class FakeBinance:
        def __init__(self, cfg, secrets, audit, *, testnet, dry_run):
            captured["exchange"] = self
            self.secrets = secrets
            self.dry_run = dry_run

        def fetch_panel(self, symbols, limit: int = 500):
            return _panel()

        def server_now(self):
            raise RuntimeError("no clock")

    _patch_ctx(monkeypatch, tmp_path, cfg)
    monkeypatch.setattr(cli, "load_secrets", lambda *a, **k: {})
    monkeypatch.setattr(cli, "BinanceExchange", FakeBinance)
    monkeypatch.setattr(cli, "run_loop",
                        lambda engine, audit, *, poll_seconds, max_iterations: captured.setdefault("engine", engine) and 0)
    monkeypatch.setattr(cli.hooks, "alert",
                        lambda cfg, *, mode=None, reason, detail="", cooldown=0: alerts.append((reason, detail)))

    assert cli.cmd_live(_args(tmp_path)) == 0
    engine = captured["engine"]
    assert engine.data_only is True
    assert captured["exchange"].dry_run is True, "数据模式只建公共行情客户端"
    assert any(reason == "data_only" for reason, _ in alerts), "启动时提醒一次当前不交易"


def test_cli_live_require_keys_still_blocks(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, require_keys="true")
    _patch_ctx(monkeypatch, tmp_path, cfg)
    monkeypatch.setattr(cli, "load_secrets", lambda *a, **k: {})

    with pytest.raises(ConfigError):
        cli.cmd_live(_args(tmp_path))


def test_cli_live_data_only_rejects_sync(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _patch_ctx(monkeypatch, tmp_path, cfg)
    monkeypatch.setattr(cli, "load_secrets", lambda *a, **k: {})

    with pytest.raises(ConfigError):
        cli.cmd_live(_args(tmp_path, sync=True))


def test_scheduler_heartbeat_marks_data_only(tmp_path):
    cfg = SimpleNamespace(
        strategy=SimpleNamespace(interval="4h"),
        data=SimpleNamespace(state_dir=tmp_path / "state"),
        execution=SimpleNamespace(mode="live"),
    )

    class Res:
        reason = "data_only"

        def to_dict(self):
            return {"reason": self.reason}

    class Engine:
        def __init__(self):
            self.cfg = cfg
            self.data_only = True

        def step(self):
            return Res()

    scheduler.run_loop(Engine(), AuditLog(tmp_path / "logs"), poll_seconds=300, max_iterations=1)

    beat = json.loads((tmp_path / "state" / "heartbeat.json").read_text(encoding="utf-8"))
    assert beat["status"] == "data_only"


def test_reason_text_has_data_only_wording():
    phrase, explain, action = letters.reason_text("data_only")
    assert "数据" in phrase
    assert action, "告警信必须给出下一步该做什么"
