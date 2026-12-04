"""发信触发点：信号变更 / 成交 / 异常告警三类，且任何发信故障都不能影响交易路径。

这里守住两条：一是信件内容要能直接读懂（标的、方向、价格、权益、原因），
二是引擎里的发信入口必须「哑」——磁盘满、配置坏、队列异常都只能记日志，不能打断 step。
"""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from batrader.config import load_config
from batrader.execution.engine import PaperEngine
from batrader.execution.scheduler import run_loop
from batrader.logging_setup import AuditLog
from batrader.notify import hooks, mail, outbox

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
max_staleness_hours = 12.0

[execution]
mode = "paper"
paper_capital = 10000.0

[web]
host = "127.0.0.1"
port = 8779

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


def _cfg(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(TOML, encoding="utf-8")
    cfg = load_config(p)
    monkeypatch.setattr(mail, "load_secrets", lambda *a, **k: SECRETS)
    return cfg


@pytest.fixture(autouse=True)
def _no_drain_subprocess(monkeypatch):
    """测试里不真起排空子进程：那会连 SMTP，还会让断言与队列写入赛跑。"""
    monkeypatch.setattr(outbox, "spawn_drain", lambda cfg: {"ok": False, "reason": "test"})


def _panel(periods=300, btc_up=True) -> pd.DataFrame:
    idx = pd.date_range("2020-01-01", periods=periods, freq="4h")
    t = np.arange(periods)
    btc = 100 * np.exp((0.004 if btc_up else -0.004) * t)
    eth = 100 * np.exp((-0.004 if btc_up else 0.004) * t)
    return pd.DataFrame({"BTCUSDT": btc, "ETHUSDT": eth}, index=idx)


def _queued(cfg) -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(outbox.stage_dir(cfg, "pending").glob("*.json"))]


def _seed_klines(cfg, panel: pd.DataFrame) -> None:
    from batrader.data.store import COLUMNS, atomic_write_csv

    for sym in panel.columns:
        close = panel[sym].astype(float)
        df = pd.DataFrame({
            "candle_begin_time": panel.index,
            "open": close.to_numpy(),
            "high": close.to_numpy(),
            "low": close.to_numpy(),
            "close": close.to_numpy(),
            "volume": 1.0,
        })[COLUMNS]
        atomic_write_csv(df, cfg.data.klines_path(sym))


# ---------- 信件内容 ----------

def test_signal_mail_shows_previous_target_and_momentum(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)

    hooks.signal_change(cfg, mode="paper", bar="2026-12-04 08:00", previous=["BTCUSDT"],
                        target=["ETHUSDT"], momentum={"ETHUSDT": 0.0612},
                        prices={"ETHUSDT": 3000.0}, equity=12345.0)

    (mail_record,) = _queued(cfg)
    assert mail_record["kind"] == "signal"
    assert "纸面" in mail_record["subject"] and "BTCUSDT" in mail_record["subject"]
    assert "ETHUSDT" in mail_record["body"] and "6.12%" in mail_record["body"]
    assert "3,000" in mail_record["body"] and "12,345" in mail_record["body"]
    assert "2026-12-04 08:00" in mail_record["body"]
    assert "ETHUSDT" in mail_record["html"]


def test_fill_mail_lists_every_leg(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)

    hooks.fills(cfg, mode="live", bar="2026-12-04 08:00", fills=[
        {"symbol": "BTCUSDT", "side": "sell", "qty": 0.5, "price": 60000.0, "fee": 3.0, "slippage_bps": 1.5},
        {"symbol": "ETHUSDT", "side": "buy", "qty": 9.0, "price": 3000.0, "fee": 2.7, "slippage_bps": None},
    ], equity_before=12000.0, equity_after=11990.0)

    (record,) = _queued(cfg)
    assert record["kind"] == "trade" and "实盘" in record["subject"]
    assert "BTCUSDT sell 0.5" in record["body"] and "ETHUSDT buy 9" in record["body"]
    assert "手续费" in record["body"] and "5.70" in record["body"]


def test_alert_mail_carries_reason_and_detail(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)

    hooks.alert(cfg, mode="paper", reason="stale_data", detail="末根 bar 2020-01-01 00:00 距今 300h")

    (record,) = _queued(cfg)
    assert record["kind"] == "risk" and "stale_data" in record["subject"]
    assert "300h" in record["body"]


def test_same_alert_reason_is_throttled_at_enqueue(tmp_path, monkeypatch):
    """调度器每 300s 醒一次，同一个故障不能刷出一队列信：入队前先按原因冷却。"""
    cfg = _cfg(tmp_path, monkeypatch)

    assert hooks.alert(cfg, mode="paper", reason="no_data", detail="第一次") is not None
    assert hooks.alert(cfg, mode="paper", reason="no_data", detail="第二次") is None
    assert len(_queued(cfg)) == 1

    assert hooks.alert(cfg, mode="paper", reason="exchange_error", detail="另一个故障") is not None
    assert len(_queued(cfg)) == 2


# ---------- 引擎接线 ----------

def test_first_step_queues_signal_and_trade_mails(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    panel = _panel()
    engine = PaperEngine(cfg)

    result = engine.step(panel, now=panel.index[-1] + pd.Timedelta(hours=1))

    assert result.processed == 1
    kinds = [r["kind"] for r in _queued(cfg)]
    assert "signal" in kinds and "trade" in kinds


def test_replay_stays_silent(tmp_path, monkeypatch):
    """全量回放会重放上万根 bar，一封都不能发。"""
    cfg = _cfg(tmp_path, monkeypatch)
    panel = _panel()
    engine = PaperEngine(cfg)
    engine.step(panel, now=panel.index[-1] + pd.Timedelta(hours=1))
    for path in outbox.stage_dir(cfg, "pending").glob("*.json"):
        path.unlink()

    engine.replay(panel, now=panel.index[-1] + pd.Timedelta(hours=1))

    assert _queued(cfg) == []


def test_stale_data_queues_risk_mail(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    panel = _panel()
    engine = PaperEngine(cfg)

    result = engine.step(panel, now=panel.index[-1] + pd.Timedelta(days=3))

    assert result.skipped and result.reason.startswith("stale_data")
    assert [r["kind"] for r in _queued(cfg)] == ["risk"]


def test_kill_switch_queues_risk_mail(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    panel = _panel()
    engine = PaperEngine(cfg)
    engine.kill_path.parent.mkdir(parents=True, exist_ok=True)
    engine.kill_path.write_text(json.dumps({"reason": "manual"}), encoding="utf-8")

    result = engine.step(panel)

    assert result.skipped and "kill_switch" in result.reason
    records = _queued(cfg)
    assert [r["kind"] for r in records] == ["risk"] and "manual" in records[0]["body"]


def test_notify_failure_never_breaks_the_trade_path(tmp_path, monkeypatch):
    """队列写不进去（磁盘满、权限错）也不能影响下单与落盘：发信只是旁路。"""
    cfg = _cfg(tmp_path, monkeypatch)
    panel = _panel()
    engine = PaperEngine(cfg)

    def boom(*a, **kw):
        raise RuntimeError("磁盘满了")

    monkeypatch.setattr(outbox, "enqueue", boom)
    result = engine.step(panel, now=panel.index[-1] + pd.Timedelta(hours=1))

    assert result.processed == 1
    assert engine.load() is not None and engine.load().last_bar == str(panel.index[-1])


def test_scheduler_queues_error_alert(tmp_path, monkeypatch):
    """调度器把 tick 判定为 error 时，同一条告警要进队列（不用等人盯页面）。"""
    cfg = _cfg(tmp_path, monkeypatch)
    _seed_klines(cfg, _panel())
    engine = PaperEngine(cfg, AuditLog(cfg.logging.dir))

    run_loop(engine, engine.audit, max_iterations=1)

    kinds = [r["kind"] for r in _queued(cfg)]
    assert "risk" in kinds, "陈旧数据必须主动报出来，沉默会被读成没有信号"


def test_mails_are_deduped_across_processes(tmp_path, monkeypatch):
    """限流状态必须在磁盘上：排空进程每次都新起一个解释器，内存缓存等于没有。"""
    cfg = _cfg(tmp_path, monkeypatch)
    monkeypatch.setattr(mail, "log_path", lambda _cfg: tmp_path / "mail.log")

    class Ok:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def login(self, u, c):
            pass

        def sendmail(self, s, r, payload):
            pass

    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", Ok)
    assert mail.send(cfg, "同一条告警", "x", secrets=SECRETS) is True
    assert mail.send(cfg, "同一条告警", "x", secrets=SECRETS) is False
    recent = json.loads((tmp_path / "mail_recent.json").read_text(encoding="utf-8"))
    assert "同一条告警" in recent
