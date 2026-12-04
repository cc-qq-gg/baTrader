"""邮件内核的容错与保密回归测试（口径移植自 quantauto/tests/test_send_email.py）。

三条不可退让的边界：
1. SMTP 建连必须有超时并按退避重试——一天没收到信和「今天没信号」不能混成一件事；
2. 默认不上抛，发送失败要能被调用方看见（返回值 + 日志），但不能打断主流程；
3. 密码/授权码绝不出现在日志、审计或邮件报文里。
"""

from __future__ import annotations

import smtplib
from email import message_from_string

import pytest

from batrader.config import load_config
from batrader.notify import mail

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


class _Conn:
    def __init__(self, owner, idx):
        self.owner = owner
        self.idx = idx

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def login(self, user, code):
        self.owner.logins.append((user, code))

    def sendmail(self, sender, recipients, payload):
        self.owner.payloads.append(payload)
        outcome = self.owner.outcomes[self.idx]
        if isinstance(outcome, Exception):
            raise outcome


class FakeSMTP:
    """按调用次序复现投递结果：True=成功，异常实例=抛它。"""

    def __init__(self, outcomes, log):
        self.outcomes = list(outcomes)
        self.log = log
        self.logins = []
        self.payloads = []

    def __call__(self, host, port, timeout=None):
        self.log.append({"host": host, "port": port, "timeout": timeout})
        return _Conn(self, len(self.log) - 1)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """SMTP / 退避 sleep / 发信日志全部换成替身：不碰网络，也不写仓库。"""
    cfg = _cfg(tmp_path)
    log, sleeps = [], []
    monkeypatch.setattr(mail, "log_path", lambda _cfg: tmp_path / "mail.log")
    monkeypatch.setattr(mail.time, "sleep", sleeps.append)
    mail.reset_rate_limit()

    def install(*outcomes):
        monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTP(outcomes, log))

    return {
        "cfg": cfg,
        "log": log,
        "sleeps": sleeps,
        "install": install,
        "sent_log": lambda: (tmp_path / "mail.log").read_text(encoding="utf-8"),
    }


def test_missing_secrets_disables_mail_without_network(env):
    """没配 [email] 时不发信、不建连，只在日志留 no_config——纸面环境不该因此报错。"""
    env["install"](AssertionError("无密钥时不应触碰 SMTP"))

    assert mail.load_mail_config({}) is None
    assert mail.send(env["cfg"], "hello", "body", secrets={}) is False
    assert env["log"] == []
    assert "status=no_config" in env["sent_log"]()


def test_smtp_connect_cannot_hang_forever(env):
    """163 的 SSL 建连偶尔要 8 秒：必须显式给 socket 超时，不能靠系统默认。"""
    env["install"](True)

    assert mail.send(env["cfg"], "timeout", "body", secrets=SECRETS) is True

    assert env["log"][0]["timeout"] == mail.SMTP_TIMEOUT
    assert 5 <= mail.SMTP_TIMEOUT <= 30, "太长会拖过调仓窗口，太短在弱网下必然失败"
    assert env["log"][0]["host"] == "smtp.example.com" and env["log"][0]["port"] == 465


def test_timeout_is_retried_with_backoff(env):
    """一次读超时不等于这封信丢了：按退避重试，第三次成功就停。"""
    env["install"](OSError("timed out"), OSError("timed out"), True)

    assert mail.send(env["cfg"], "retry", "body", secrets=SECRETS) is True

    assert len(env["log"]) == 3
    assert env["sleeps"] == list(mail.SMTP_BACKOFF)
    assert "status=sent\tsubject=retry" in env["sent_log"]()


def test_smtp_exception_shares_the_retry_path(env):
    """认证失败、被拒这类 SMTPException 和网络错误走同一条重试路径。"""
    env["install"](smtplib.SMTPAuthenticationError(535, b"bad"), True)

    assert mail.send(env["cfg"], "smtp-error", "body", secrets=SECRETS) is True
    assert len(env["log"]) == 2 and "status=sent" in env["sent_log"]()


def test_failures_stay_quiet_by_default(env):
    """发信失败不能打断调用方：返回 False + 日志记 send_error。"""
    env["install"](OSError("timed out"), OSError("timed out"), OSError("timed out"))

    assert mail.send(env["cfg"], "quiet", "body", secrets=SECRETS) is False
    assert "status=send_error" in env["sent_log"]()


def test_callers_can_ask_to_be_told(env):
    """排空进程要靠返回值决定信件去留，显式 raise_on_error 时全失败必须上抛。"""
    env["install"](OSError("timed out"), OSError("timed out"), OSError("timed out"))

    with pytest.raises(RuntimeError):
        mail.send(env["cfg"], "loud", "body", raise_on_error=True, secrets=SECRETS)
    assert "status=send_error" in env["sent_log"]()


def test_same_subject_is_rate_limited(env):
    """同一主题在窗口内只发一次，防止轮询把邮箱刷爆。"""
    env["install"](True, True)

    assert mail.send(env["cfg"], "重复告警", "body", secrets=SECRETS) is True
    assert mail.send(env["cfg"], "重复告警", "body", secrets=SECRETS) is False

    assert len(env["log"]) == 1
    assert "status=skipped_rate_limit" in env["sent_log"]()


def test_different_subject_bypasses_the_limiter(env):
    """限流按主题分桶：新 bar 的新告警不能被上一条吃掉（主题里带时间即天然区分）。"""
    env["install"](True, True)

    assert mail.send(env["cfg"], "调仓 2026-12-04 08:00", "a", secrets=SECRETS) is True
    assert mail.send(env["cfg"], "调仓 2026-12-04 12:00", "b", secrets=SECRETS) is True
    assert len(env["log"]) == 2


def test_html_alternative_keeps_plain_fallback(env):
    """带 HTML 时发 multipart/alternative：客户端渲染 HTML，纯文本兜底。"""
    env["install"](True)

    mail.send(env["cfg"], "带图", "纯文本行", html_content="<p>HTML 行</p>", secrets=SECRETS)

    parts = _parts_of(_payload_of(env))
    assert parts["text/plain"] == "纯文本行"
    assert parts["text/html"] == "<p>HTML 行</p>"


def _parts_of(payload: str) -> dict[str, str]:
    """把 MIME 报文拆成 {content-type: 解码正文}：非 ASCII 正文是 base64 的，不能直接 in 判断。"""
    message = message_from_string(payload)
    return {
        part.get_content_type(): part.get_payload(decode=True).decode("utf-8")
        for part in message.walk()
        if part.get_content_maintype() != "multipart"
    }


def test_password_never_reaches_log_or_message(env):
    """授权码只出现在 SMTP 登录里，日志与报文正文/头部都不能带。"""
    env["install"](True)

    mail.send(env["cfg"], "保密", "正文含关键字", secrets=SECRETS)

    assert "s3cr3t-passcode" not in env["sent_log"]()
    assert "s3cr3t-passcode" not in _payload_of(env)
    assert ("bot@example.com", "s3cr3t-passcode") in _logins_of(env)


def _payload_of(env):
    conn = _last_smtp(env)
    return "\n".join(conn.payloads)


def _logins_of(env):
    return _last_smtp(env).logins


def _last_smtp(env):
    # FakeSMTP 实例被 monkeypatch 覆盖在 mail.smtplib.SMTP_SSL 上
    return mail.smtplib.SMTP_SSL
