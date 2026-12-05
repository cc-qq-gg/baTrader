"""发信触发点：成交信做重、其余从简，且任何发信故障都不能影响交易路径。

内容口径（对齐 quantauto/astock/daily.py）：
- 主题必须自带中文结论，且含 bar 时间——`mail.py` 按主题限流 1800s，撞主题会吃掉第二封；
- 成交信要能回答「为什么动、动得怎么样、最近十笔对比」，其余两类只留结论与处理；
- 滑点必须标出实测/设定：纸面按 paper_slippage_bps 撮合，写成实测就是把估算读成测量。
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
paper_slippage_bps = 5.0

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

SIGNAL = {
    "bar": "2026-12-05 12:00:00",
    "previous": ["BTCUSDT"],
    "target": ["ETHUSDT"],
    "rows": [
        {"symbol": "ETHUSDT", "momentum": 0.0612, "rank": 1, "weight": 1.0},
        {"symbol": "BTCUSDT", "momentum": -0.012, "rank": 2, "weight": 0.0},
    ],
    "entry": 0.05,
    "exit": 0.0,
    "top_k": 1,
    "n": 120,
}

FILLS = [
    {"symbol": "BTCUSDT", "side": "sell", "qty": 0.0312, "price": 89980.0,
     "fee": 2.80, "slippage_bps": 3.9, "signal_price": 90015.5},
    {"symbol": "ETHUSDT", "side": "buy", "qty": 3.2041, "price": 3120.5,
     "fee": 3.15, "slippage_bps": 8.0, "signal_price": 3118.0},
]

LEG_JOURNAL = [
    {"bar": "2026-11-04 12:00:00", "symbol": "UNIUSDT", "side": "buy", "qty": 2809.74,
     "price": 7.67, "fee": 21.57, "slippage_bps": 5.0},
    {"bar": "2026-11-05 12:00:00", "symbol": "UNIUSDT", "side": "sell", "qty": 2809.74,
     "price": 6.776, "fee": 19.04, "slippage_bps": 5.0},
]


def _cfg(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(TOML, encoding="utf-8")
    cfg = load_config(p)
    monkeypatch.setattr(mail, "load_secrets", lambda *a, **k: SECRETS)
    return cfg


def _journal(tmp_path, records) -> str:
    path = tmp_path / "journal.jsonl"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
                    encoding="utf-8")
    return str(path)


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


# ---------- 成交信（做重） ----------

def test_trade_mail_leads_with_result_and_short_flow(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)

    hooks.fills(cfg, mode="live", bar="2026-12-05 12:00:00", fills=FILLS,
                equity_before=12345.67, equity_after=12339.72, signal=SIGNAL,
                measured=True, counters={"trades": 137, "fees_paid": 1234.56})

    (record,) = _queued(cfg)
    assert record["kind"] == "trade"
    subject = record["subject"]
    assert "实盘" in subject and "4h" in subject and "成交" in subject
    assert "BTC→ETH" in subject, "通知栏一行就截断，标的流向必须进主题"
    assert "12-05 12:00" in subject and "滑点 6.0bp" in subject


def test_trade_mail_has_reason_fill_and_wear_blocks(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)

    hooks.fills(cfg, mode="live", bar="2026-12-05 12:00:00", fills=FILLS,
                equity_before=12345.67, equity_after=12339.72, signal=SIGNAL,
                measured=True, counters={"trades": 137, "fees_paid": 1234.56})

    body = _queued(cfg)[0]["body"]
    for block in ("结论", "依据", "成交", "参数", "说明"):
        assert block in body
    assert "demo · 4h · 2026-12-05 12:00 UTC · 实盘" in body
    assert "+6.12%" in body and "第 1" in body, "信号依据要给出动量与排名"
    assert "已平仓" in body and "目标 100.0%" in body
    assert "开仓 5.00%" in body and "平仓 0.00%" in body
    assert "137 笔" in body and "1,234.56" in body


def test_flat_target_reads_as_closing_not_buying_usdt(tmp_path, monkeypatch):
    """快照用 ["USDT"] 表示空仓：结论要写「回到 USDT」，不能写成建仓一只叫 USDT 的币。"""
    cfg = _cfg(tmp_path, monkeypatch)
    flat = dict(SIGNAL, previous=["UNIUSDT"], target=["USDT"])

    hooks.fills(cfg, mode="paper", bar="2026-12-05 12:00:00",
                fills=[{"symbol": "UNIUSDT", "side": "sell", "qty": 2809.74, "price": 6.776,
                        "fee": 19.04, "signal_price": 6.776, "bar": "2026-12-05 12:00:00"}],
                signal=flat, measured=False)

    body = _queued(cfg)[0]["body"]
    assert "平仓 UNI，回到 USDT" in body and "建仓 USDT" not in body


def test_trade_mail_shows_fill_versus_signal_price(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)

    hooks.fills(cfg, mode="live", bar="2026-12-05 12:00:00", fills=FILLS,
                equity_before=12345.67, equity_after=12339.72, signal=SIGNAL, measured=True)

    body = _queued(cfg)[0]["body"]
    assert "BTCUSDT sell" in body and "89,980" in body
    assert "信号 90,015.5" in body and "滑点 3.9bp" in body
    assert "权益  12,345.67 → 12,339.72" in body


def test_slippage_is_labelled_measured_or_assumed(tmp_path, monkeypatch):
    """纸面滑点是配置里的设定值，标成实测就是把估算读成测量。"""
    cfg = _cfg(tmp_path, monkeypatch)

    hooks.fills(cfg, mode="live", bar="2026-12-05 12:00", fills=FILLS, signal=SIGNAL, measured=True)
    hooks.fills(cfg, mode="paper", bar="2026-12-05 16:00", fills=FILLS, signal=SIGNAL, measured=False)

    live, paper = _queued(cfg)
    assert "实测" in live["body"] and "设定" not in live["body"]
    assert "设定" in paper["body"] and "设定" in paper["html"]
    assert "纸面" in paper["subject"]


def test_trade_mail_pulls_recent_legs_from_journal(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    journal = _journal(tmp_path, LEG_JOURNAL)

    hooks.fills(cfg, mode="live", bar="2026-11-05 12:00:00", fills=FILLS, signal=SIGNAL,
                measured=True, journal=journal,
                counters={"trades": 137, "fees_paid": 1234.56})

    body = _queued(cfg)[0]["body"]
    assert "最近十笔" in body
    assert "-11.83%" in body and "11-04 12:00 → 11-05 12:00" in body
    assert "6 根" in body and "40.61" in body


def test_trade_mail_survives_missing_journal(tmp_path, monkeypatch):
    """第一笔成交前没有日志：历史块留空，信照发。"""
    cfg = _cfg(tmp_path, monkeypatch)

    hooks.fills(cfg, mode="live", bar="2026-12-05 12:00", fills=FILLS, signal=SIGNAL,
                measured=True, journal=str(tmp_path / "nope.jsonl"))

    body = _queued(cfg)[0]["body"]
    assert "BTCUSDT sell" in body and "最近十笔" not in body


def test_html_uses_mobile_card_not_monospace_dump(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)

    hooks.fills(cfg, mode="live", bar="2026-12-05 12:00", fills=FILLS, signal=SIGNAL,
                measured=True, counters={"trades": 8, "fees_paid": 12.3})

    html = _queued(cfg)[0]["html"]
    assert "max-width:480px" in html and "-apple-system" in html
    assert "BTC→ETH" in html or "BTC" in html
    assert "最近十笔" not in html


# ---------- 信号信 / 告警信（从简） ----------

def test_signal_mail_is_brief_and_flagged_unfilled(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)

    hooks.signal_change(cfg, mode="live", bar="2026-12-05 12:00:00", previous=["BTCUSDT"],
                        target=["ETHUSDT"], momentum={"ETHUSDT": 0.0612},
                        prices={"ETHUSDT": 3000.0}, equity=12345.0, reason="订单未确认")

    (record,) = _queued(cfg)
    assert record["kind"] == "signal"
    assert record["subject"].startswith("实盘 4h 换仓信号 BTC→ETH")
    assert "未成交" in record["subject"]
    body_lines = [line for line in record["body"].splitlines() if line.strip()]
    assert len(body_lines) <= 5, "信号信只是兜底，不能长成第二封成交信"
    assert "最近十笔" not in record["body"] and "依据" not in record["body"]
    assert "订单未确认" in record["body"]


def test_alert_mail_reads_as_chinese_with_next_step(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)

    hooks.alert(cfg, mode="live", reason="stale_live_data",
                detail="末根已收盘 bar 2026-12-04 08:00，距今 16.0h，超过阈值 9h，本次不调仓")

    (record,) = _queued(cfg)
    assert record["kind"] == "risk"
    assert "数据过期" in record["subject"], "告警主题要能直接读懂"
    assert "stale_live_data" not in record["subject"] and "stale_live_data" in record["body"]
    assert "处理" in record["body"] and "batrader fetch" in record["body"]
    assert "16.0h" in record["body"]
    assert "max-width:480px" in record["html"]


def test_unknown_alert_reason_falls_back_to_the_code(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)

    hooks.alert(cfg, mode="paper", reason="brand_new_code", detail="没进表的原因")

    (record,) = _queued(cfg)
    assert "brand_new_code" in record["subject"]
    assert "batrader mail --check" in record["body"]


def test_kill_switch_alert_tells_how_to_resume(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)

    hooks.alert(cfg, mode="live", reason="kill_switch", detail="manual")

    body = _queued(cfg)[0]["body"]
    assert "停机" in body and "batrader resume" in body


def test_same_alert_reason_is_throttled_at_enqueue(tmp_path, monkeypatch):
    """调度器每 300s 醒一次，同一个故障不能刷出一队列信：入队前先按原因冷却。"""
    cfg = _cfg(tmp_path, monkeypatch)

    assert hooks.alert(cfg, mode="paper", reason="no_data", detail="第一次") is not None
    assert hooks.alert(cfg, mode="paper", reason="no_data", detail="第二次") is None
    assert len(_queued(cfg)) == 1

    assert hooks.alert(cfg, mode="paper", reason="exchange_error", detail="另一个故障") is not None
    assert len(_queued(cfg)) == 2


# ---------- 引擎接线 ----------

def test_step_with_fills_queues_only_the_trade_mail(tmp_path, monkeypatch):
    """同一根 bar 既有信号又有成交时只发一封：两封信说同一件事是刷屏。"""
    cfg = _cfg(tmp_path, monkeypatch)
    panel = _panel()
    engine = PaperEngine(cfg)

    result = engine.step(panel, now=panel.index[-1] + pd.Timedelta(hours=1))

    assert result.processed == 1
    records = _queued(cfg)
    assert [r["kind"] for r in records] == ["trade"]
    assert "依据" in records[0]["body"] and "设定" in records[0]["body"]


def test_catchup_across_bars_still_queues_one_trade_mail(tmp_path, monkeypatch):
    """补跑跨多根 bar 时攒成一封，不让一次停机变成 N 封信。"""
    cfg = _cfg(tmp_path, monkeypatch)
    panel = _panel()
    engine = PaperEngine(cfg)
    engine.reset()
    st = engine.load()
    st.last_bar = str(panel.index[-4])
    st.last_target = []
    engine.save(st)

    engine.step(panel, now=panel.index[-1] + pd.Timedelta(hours=1), limit_pending=False)

    assert [r["kind"] for r in _queued(cfg)] == ["trade"]


def test_batch_merges_fills_from_several_bars_into_one_letter(tmp_path, monkeypatch):
    rows = [{"symbol": "BTCUSDT", "momentum": 0.08, "rank": 1, "weight": 1.0},
            {"symbol": "ETHUSDT", "momentum": 0.02, "rank": 2, "weight": 0.0}]
    cfg = _cfg(tmp_path, monkeypatch)
    batch = hooks.Batch(cfg, mode="live", measured=True)

    batch.note_signal(bar="2026-12-05 12:00:00", previous=[], target=["BTCUSDT"], rows=rows)
    batch.add_fills([{"symbol": "BTCUSDT", "side": "buy", "qty": 0.1, "price": 90000.0,
                      "fee": 0.9, "slippage_bps": 2.0}], equity_before=10000.0, equity_after=10000.0)
    batch.note_signal(bar="2026-12-05 16:00:00", previous=["BTCUSDT"], target=["ETHUSDT"], rows=rows)
    batch.add_fills([{"symbol": "ETHUSDT", "side": "buy", "qty": 3.0, "price": 3000.0,
                      "fee": 0.9, "slippage_bps": 4.0}], equity_before=10000.0, equity_after=9990.0)
    batch.flush()

    (record,) = _queued(cfg)
    assert record["kind"] == "trade"
    assert "12-05 16:00" in record["subject"], "主题取最后一根 bar，正文里保留每笔的时间"
    assert "2026-12-05 12:00" in record["body"] and "2026-12-05 16:00" in record["body"]


def test_batch_without_fill_falls_back_to_brief_signal(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    batch = hooks.Batch(cfg, mode="live", measured=True)

    batch.note_signal(bar="2026-12-05 12:00:00", previous=["BTCUSDT"], target=["ETHUSDT"],
                      rows=[], reason="订单未确认")
    batch.flush()

    (record,) = _queued(cfg)
    assert record["kind"] == "signal" and "未成交" in record["subject"]


def test_target_change_without_fill_queues_brief_signal_mail(tmp_path, monkeypatch):
    """目标变了但一笔没成交（已空仓、凑不足最小名义额）时，仍要有一封可读的简版信。"""
    cfg = _cfg(tmp_path, monkeypatch)
    idx = pd.date_range("2020-01-01", periods=120, freq="4h")
    panel = pd.DataFrame({"BTCUSDT": 100.0, "ETHUSDT": 50.0}, index=idx)
    engine = PaperEngine(cfg)
    engine.reset()
    st = engine.load()
    st.last_bar = str(idx[-2])
    st.last_target = ["BTCUSDT"]        # 记账说还持有 BTC，实际空仓：信号要求清仓
    engine.save(st)

    result = engine.step(panel, now=idx[-1] + pd.Timedelta(hours=1))

    records = _queued(cfg)
    assert result.processed == 1
    assert [r["kind"] for r in records] == ["signal"]
    assert len([line for line in records[0]["body"].splitlines() if line.strip()]) <= 5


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
