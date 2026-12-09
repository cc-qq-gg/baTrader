"""outbox 队列：交易进程只落盘、独立子进程排空，保证发信永远拖不到调仓路径上。

这里要守住的性质：入队绝不联网、绝不抛；一封信只会被一个排空进程拿走；
网络失败留在队列里下次重试，重试上限后进死信而不是无限堆着。
"""

from __future__ import annotations

import json
import os
import sys
import time

import pytest

from batrader.config import load_config
from batrader.notify import mail, outbox

TOML = """
[strategy]
name = "demo"
universe = ["BTCUSDT", "ETHUSDT"]
interval = "4h"
n = 20
cost_bps = 10.0

[data]
raw_dir = "data/raw"
klines_dir = "data/klines"
manifest_dir = "data/manifests"
backtest_dir = "data/backtest"
state_dir = "data/state"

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


def _cfg(tmp_path):
    (tmp_path / "config").mkdir()
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(TOML, encoding="utf-8")
    return load_config(p)


def _files(cfg, stage):
    return sorted(outbox.stage_dir(cfg, stage).glob("*.json"))


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """默认把 SMTP 换成「碰了就报错」：入队路径必须完全离线。"""

    def boom(*a, **kw):
        raise AssertionError("入队阶段绝不能触碰 SMTP")

    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", boom)


@pytest.fixture
def recorder(monkeypatch):
    """把 mail.send 换成可编程的替身，避免真发信与真实退避等待。"""

    class Rec:
        def __init__(self, outcome=True):
            self.outcome = outcome
            self.calls = []

        def __call__(self, cfg, subject, content="", html_content=None, *, secrets=None, **kw):
            self.calls.append(subject)
            if self.outcome is True:
                return True
            if self.outcome is False:
                return False
            raise self.outcome

    def install(outcome=True):
        rec = Rec(outcome)
        monkeypatch.setattr(outbox.mail, "send", rec)
        return rec

    return install


def test_conftest_blocks_spawning_the_real_drainer():
    """护栏自检：排空子进程读的是真实 secrets，测试里必须一只都起不来。

    之前 conftest 只是删掉 BATRADER_MAIL_DRY_RUN，子进程照样继承了干净的 env 加真实密钥，
    于是跑一遍测试就往真实邮箱灌几十封。拦在 spawn 这一步才是唯一可靠的。
    """
    import subprocess

    with pytest.raises(AssertionError):
        subprocess.Popen([sys.executable, "-m", "batrader.notify.outbox", "/tmp/strategy.toml"])


def test_enqueue_only_writes_a_file(tmp_path, recorder):
    """入队 = 落一个 json：不联网、不等 SMTP，交易进程里最贵的一步是 os.replace。"""
    cfg = _cfg(tmp_path)
    send = recorder()

    path = outbox.enqueue(cfg, "signal", "调仓 2026-12-04 08:00", "BTCUSDT ← USDT", html="<p>x</p>", secrets=SECRETS)

    assert path is not None and path.exists()
    assert send.calls == []
    assert [p.name for p in _files(cfg, "pending")] == [path.name]
    record = _read(path)
    assert record["kind"] == "signal" and record["subject"] == "调仓 2026-12-04 08:00"
    assert record["attempts"] == 0 and record["html"] == "<p>x</p>"


def test_enqueue_skips_when_mail_not_configured(tmp_path):
    """没配密钥时入队返回 None 且不落文件：纸面环境不会堆一队列发不出去的信。"""
    cfg = _cfg(tmp_path)

    assert outbox.enqueue(cfg, "risk", "stale", "数据过期", secrets={}) is None
    assert _files(cfg, "pending") == []


def test_drain_sends_and_clears(tmp_path, recorder):
    cfg = _cfg(tmp_path)
    send = recorder(True)
    outbox.enqueue(cfg, "trade", "成交 BTCUSDT", "买入 0.5", secrets=SECRETS)

    result = outbox.drain(cfg, secrets=SECRETS)

    assert result == {"sent": 1, "failed": 0, "dead": 0}
    assert send.calls == ["成交 BTCUSDT"]
    assert _files(cfg, "pending") == [] and _files(cfg, "sending") == []


def test_drain_keeps_failed_mail_for_retry(tmp_path, recorder):
    """发不成功要留在队列里：这次没网不等于这封信不该发。"""
    cfg = _cfg(tmp_path)
    send = recorder(False)
    outbox.enqueue(cfg, "risk", "订单超时", "BTCUSDT", secrets=SECRETS)

    result = outbox.drain(cfg, secrets=SECRETS)

    assert result["failed"] == 1 and send.calls == ["订单超时"]
    pending = _files(cfg, "pending")
    assert len(pending) == 1 and _read(pending[0])["attempts"] == 1


def test_dead_letter_after_max_attempts(tmp_path, recorder):
    """重试到上限就转死信，别让它永远占着队列；死信文件仍可读，用于事后复盘。"""
    cfg = _cfg(tmp_path)
    recorder(False)
    outbox.enqueue(cfg, "risk", "一直失败", "x", secrets=SECRETS)
    path = _files(cfg, "pending")[0]
    record = _read(path)
    record["attempts"] = outbox.MAX_ATTEMPTS - 1
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")

    result = outbox.drain(cfg, secrets=SECRETS)

    assert result["dead"] == 1 and _files(cfg, "pending") == []
    dead = _files(cfg, "dead")
    assert len(dead) == 1 and _read(dead[0])["last_error"]


def test_claim_hands_one_mail_to_one_drainer(tmp_path):
    """两个排空进程同时抢同一封信时，只能有一个拿到：靠 os.rename 的原子性，不加锁。"""
    cfg = _cfg(tmp_path)
    path = outbox.enqueue(cfg, "signal", "只发一次", "x", secrets=SECRETS)

    first = outbox.claim(path)
    second = outbox.claim(path)

    assert first is not None and first.exists()
    assert second is None


def test_stale_sending_is_reclaimed(tmp_path, recorder):
    """排空进程发一半崩了，信不能永远卡在 sending：超时后回收重发。"""
    cfg = _cfg(tmp_path)
    send = recorder(True)
    path = outbox.enqueue(cfg, "trade", "崩溃前未发完", "x", secrets=SECRETS)
    claimed = outbox.claim(path)
    old = time.time() - outbox.SENDING_STALE_SECONDS - 10
    os.utime(claimed, (old, old))

    result = outbox.drain(cfg, secrets=SECRETS)

    assert result["sent"] == 1 and send.calls == ["崩溃前未发完"]
    assert _files(cfg, "sending") == [] and _files(cfg, "pending") == []


def test_spawn_drain_starts_one_child_only(tmp_path, monkeypatch):
    """重复点击/多个 tick 同时唤醒，也只能有一个发送进程在跑。"""
    cfg = _cfg(tmp_path)
    calls = []

    class FakeProc:
        pid = 434343

        def __init__(self, cmd, **kwargs):
            calls.append(cmd)

    monkeypatch.setattr(outbox.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(outbox, "_pid_alive", lambda pid: True)

    first = outbox.spawn_drain(cfg)
    second = outbox.spawn_drain(cfg)

    assert first["ok"] is True and first["pid"] == 434343
    assert second == {"ok": False, "reason": "already_running", "pid": 434343}
    assert calls == [[sys.executable, "-m", "batrader.notify.outbox", str(cfg.path)]]


def test_run_drains_and_reports(tmp_path, recorder):
    """`python -m batrader.notify.outbox <cfg>` 的入口：排空成功返回 0。"""
    cfg = _cfg(tmp_path)
    recorder(True)
    outbox.enqueue(cfg, "risk", "入口测试", "x", secrets=SECRETS)

    monkey = pytest.MonkeyPatch()
    monkey.setattr(outbox, "load_secrets", lambda: SECRETS)
    try:
        assert outbox.run(cfg.path) == 0
    finally:
        monkey.undo()
    assert _files(cfg, "pending") == []
