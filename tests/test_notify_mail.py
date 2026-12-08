"""邮件内核的容错与保密回归测试（口径移植自 quantauto/tests/test_send_email.py）。

三条不可退让的边界：
1. SMTP 建连必须有超时并按退避重试——一天没收到信和「今天没信号」不能混成一件事；
2. 默认不上抛，发送失败要能被调用方看见（返回值 + 日志），但不能打断主流程；
3. 密码/授权码绝不出现在日志、审计或邮件报文里。
4. 演练模式（`BATRADER_MAIL_DRY_RUN` / `[email] dry_run`）一封都不出网，
   但渲染、限流、队列计数要跟真发完全一致——否则验的是另一条路。
"""

from __future__ import annotations

import json
import smtplib
from email import message_from_string
from pathlib import Path

import pytest

from batrader import cli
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


# ---------- CLI：batrader mail ----------

def _cli(tmp_path, monkeypatch, *, secrets=SECRETS, outcomes=(True,)):
    """把 CLI 的密钥来源、发信日志与 SMTP 全换成替身：cmd_mail 的返回值就是退出码。"""
    cfg = _cfg(tmp_path)
    log = []
    monkeypatch.setattr(cli, "load_secrets", lambda *a, **k: secrets)
    monkeypatch.setattr(mail, "load_secrets", lambda *a, **k: secrets)
    monkeypatch.setattr(mail, "log_path", lambda _cfg: tmp_path / "mail.log")
    monkeypatch.setattr(mail.time, "sleep", lambda s: None)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTP(list(outcomes), log))
    return cfg, log


def test_mail_check_reports_missing_config(tmp_path, monkeypatch, capsys):
    cfg, _ = _cli(tmp_path, monkeypatch, secrets={})

    assert cli.main(["--config", str(cfg.path), "mail", "--check"]) == 1
    assert "未配置" in capsys.readouterr().out


def test_mail_check_hides_password(tmp_path, monkeypatch, capsys):
    cfg, _ = _cli(tmp_path, monkeypatch)

    assert cli.main(["--config", str(cfg.path), "mail", "--check"]) == 0
    out = capsys.readouterr().out
    assert "smtp.example.com" in out and "owner@example.com" in out
    assert "s3cr3t-passcode" not in out


def test_mail_test_with_real_flag_sends(tmp_path, monkeypatch, capsys):
    cfg, log = _cli(tmp_path, monkeypatch)

    assert cli.main(["--config", str(cfg.path), "mail", "--test", "--real"]) == 0
    assert log, "--real 必须真建一次 SMTP 连接"
    assert "status=sent" in (tmp_path / "mail.log").read_text(encoding="utf-8")


def test_mail_send_queues_then_drains_in_foreground(tmp_path, monkeypatch):
    cfg, _ = _cli(tmp_path, monkeypatch)

    assert cli.main(["--config", str(cfg.path), "mail", "--send", "手工提醒",
                     "--body", "看一眼"]) == 0
    assert list(outbox.stage_dir(cfg, "pending").glob("*.json")) == []
    assert "手工提醒" in (tmp_path / "mail.log").read_text(encoding="utf-8")


def test_mail_drain_reports_failure_exit_code(tmp_path, monkeypatch, capsys):
    cfg, _ = _cli(tmp_path, monkeypatch,
                  outcomes=[OSError("网络断了"), OSError("网络断了"), OSError("网络断了")])
    outbox.enqueue(cfg, "risk", "待排空", "x", secrets=SECRETS)

    assert cli.main(["--config", str(cfg.path), "mail", "--drain"]) == 1
    assert '"failed": 1' in capsys.readouterr().out


# ---------- 演练模式：跑测试与验收时一封都不出网 ----------


def _dry() -> dict:
    """把密钥里的演练位置打开（env 之外的第二个开关）。"""
    return {**SECRETS, "email": {**SECRETS["email"], "dry_run": True}}


def _archives(env) -> list[Path]:
    return sorted(mail.dryrun_dir(env["cfg"]).glob("*.txt"))


def _only_archive(env) -> str:
    files = _archives(env)
    assert len(files) == 1, f"演练正文只该落一封，实际 {[f.name for f in files]}"
    return files[0].read_text(encoding="utf-8")


def test_pytest_guard_blocks_real_smtp():
    """护栏本身：没装 SMTP 替身时，真连一定被 conftest 拦下而不是发出去。"""
    mc = mail.load_mail_config(SECRETS)
    with pytest.raises(AssertionError, match="不许真连 SMTP"):
        mail._deliver(mc, mail._build(mc, "护栏", "正文", None))


def test_default_mode_still_delivers(env):
    """默认必须还是真发：演练开关不能把生产告警悄悄静音——没发出去的信等于没报警。"""
    env["install"](True)

    assert mail.dry_run_enabled(SECRETS) is False
    assert mail.send(env["cfg"], "默认真发", "body", secrets=SECRETS) is True
    assert len(env["log"]) == 1 and "status=sent" in env["sent_log"]()


def test_env_var_switches_to_dry_run(env, monkeypatch):
    monkeypatch.setenv(mail.DRY_RUN_ENV, "1")
    env["install"](AssertionError("演练模式不该连 SMTP"))

    assert mail.dry_run_enabled(SECRETS) is True
    assert mail.send(env["cfg"], "演练", "调仓正文", secrets=SECRETS) is True

    assert "status=dry_run\tsubject=演练" in env["sent_log"]()
    assert mail.dryrun_dir(env["cfg"]).is_dir(), "演练正文要落盘，否则等于没验过渲染"


def test_secrets_key_switches_to_dry_run(env):
    """不方便改环境变量时（cron、pm2 常驻），密钥文件里的 [email] dry_run 同样能挡下。"""
    env["install"](AssertionError("演练模式不该连 SMTP"))

    assert mail.dry_run_enabled(_dry()) is True
    assert mail.send(env["cfg"], "密钥演练", "x", secrets=_dry()) is True
    assert "status=dry_run" in env["sent_log"]()


def test_env_var_wins_over_secrets(env, monkeypatch):
    """验收脚本只改 env 就能挡住真发，不用去动 config/secrets.toml；反过来也要能强制真发。"""
    env["install"](True)
    monkeypatch.setenv(mail.DRY_RUN_ENV, "0")
    assert mail.dry_run_enabled(_dry()) is False, "env=0 要能把密钥里的演练压回真发"
    monkeypatch.setenv(mail.DRY_RUN_ENV, "1")
    wet = {**SECRETS, "email": {**SECRETS["email"], "dry_run": False}}
    assert mail.dry_run_enabled(wet) is True, "env=1 要能把密钥里的真发压成演练"


def test_only_truthy_env_values_enable_dry_run(env, monkeypatch):
    """开关认值：写了 BATRADER_MAIL_DRY_RUN=0 还当成开启，会把生产告警吞掉。"""
    for value in ("0", "false", "no", ""):
        monkeypatch.setenv(mail.DRY_RUN_ENV, value)
        assert mail.dry_run_enabled(SECRETS) is False, f"{value!r} 不该被当成开启"
    monkeypatch.setenv(mail.DRY_RUN_ENV, "true")
    assert mail.dry_run_enabled(SECRETS) is True


def test_explicit_argument_beats_both_switches(env, monkeypatch):
    """send(dry_run=…) 是调用方的显式意图，压过 env 与密钥；CLI 的 --real 靠它。"""
    env["install"](True)
    monkeypatch.setenv(mail.DRY_RUN_ENV, "1")
    assert mail.send(env["cfg"], "强制真发", "x", secrets=SECRETS, dry_run=False) is True
    assert len(env["log"]) == 1

    monkeypatch.delenv(mail.DRY_RUN_ENV)
    assert mail.send(env["cfg"], "强制演练", "x", secrets=SECRETS, dry_run=True) is True
    assert len(env["log"]) == 1, "显式演练不该再连 SMTP"
    assert "status=dry_run" in env["sent_log"]()


def _mime_of(text: str) -> str:
    """存档 = 几行说明 + 空行 + MIME 原文；把原文切出来才喂得进 email 解析。"""
    return text.split("\n\n", 1)[1]


def test_dry_run_archives_the_rendered_letter(env, monkeypatch):
    """存档的必须是真发那份信：同一条 _build 渲染，头部与两个正文分片都对得上。

    不对比整段字节是因为 MIMEMultipart 的 boundary 每次都随机——那是报文自身的属性，
    跟演练与否无关。
    """
    env["install"](True)
    mail.send(env["cfg"], "逐位对拍", "纯文本行", html_content="<p>HTML 行</p>", secrets=SECRETS)
    real = _payload_of(env)

    mail._recent_path(env["cfg"]).unlink()  # 同一主题绕开限流，换模式再发一次
    monkeypatch.setenv(mail.DRY_RUN_ENV, "1")
    assert mail.send(env["cfg"], "逐位对拍", "纯文本行", html_content="<p>HTML 行</p>", secrets=SECRETS) is True

    archived = _only_archive(env)
    assert "未投递" in archived and mail.DRY_RUN_ENV in archived, "存档得让人一眼看出是没发出去的信"
    mime = _mime_of(archived)
    assert _parts_of(mime) == _parts_of(real)
    assert [ln for ln in real.splitlines() if ln.startswith(("From:", "To:", "Subject:"))] == \
        [ln for ln in mime.splitlines() if ln.startswith(("From:", "To:", "Subject:"))]
    assert "s3cr3t-passcode" not in archived, "存档里不能出现授权码"


def test_dry_run_archive_has_a_readable_preview(env, monkeypatch):
    """存档不能只留 base64：用日志代替邮箱的前提是日志能读，不该还要人去解码。"""
    monkeypatch.setenv(mail.DRY_RUN_ENV, "1")
    env["install"](AssertionError("演练模式不该连 SMTP"))

    assert mail.send(env["cfg"], "可读预览", "这行要能直接读出来",
                     html_content="<p>HTML 行</p>", secrets=SECRETS) is True

    archived = _only_archive(env)
    assert "这行要能直接读出来" in archived
    assert "纯文本预览" in archived


def test_dry_run_still_rate_limits(env, monkeypatch):
    """演练也吃限流：验收时看到的发送条数必须跟生产口径一样。"""
    monkeypatch.setenv(mail.DRY_RUN_ENV, "1")
    env["install"](AssertionError("演练模式不该连 SMTP"))

    assert mail.send(env["cfg"], "限流演练", "x", secrets=SECRETS) is True
    assert mail.send(env["cfg"], "限流演练", "x", secrets=SECRETS) is False
    assert "status=skipped_rate_limit" in env["sent_log"]()


def test_dry_run_keeps_queue_drain_comparable(env, monkeypatch):
    """排空进程走同一条路：演练后 pending 归零、计数记 sent，跟真发一样可对比。"""
    monkeypatch.setenv(mail.DRY_RUN_ENV, "1")
    env["install"](AssertionError("演练模式不该连 SMTP"))
    outbox.enqueue(env["cfg"], "risk", "队列演练", "x", secrets=SECRETS)

    assert outbox.drain(env["cfg"], secrets=SECRETS) == {"sent": 1, "failed": 0, "dead": 0}
    assert list(outbox.stage_dir(env["cfg"], "pending").glob("*.json")) == []
    assert len(_archives(env)) == 1


def test_dry_run_archive_is_pruned(env, monkeypatch):
    """邮箱要满了，磁盘也不能被演练正文灌满：只留最近几封。"""
    monkeypatch.setenv(mail.DRY_RUN_ENV, "1")
    monkeypatch.setattr(mail, "DRY_RUN_KEEP", 3)
    env["install"](AssertionError("演练模式不该连 SMTP"))

    for i in range(5):
        assert mail.send(env["cfg"], f"归档 {i}", "x", secrets=SECRETS) is True

    assert len(_archives(env)) == 3


def test_mail_check_prints_dry_run_mode(tmp_path, monkeypatch, capsys):
    cfg, log = _cli(tmp_path, monkeypatch)
    monkeypatch.setenv(mail.DRY_RUN_ENV, "1")

    assert cli.main(["--config", str(cfg.path), "mail", "--check"]) == 0
    out = capsys.readouterr().out
    assert log == []
    assert "投递模式" in out and "演练" in out and "--real" in out


def test_mail_check_prints_real_mode(tmp_path, monkeypatch, capsys):
    cfg, _ = _cli(tmp_path, monkeypatch)

    assert cli.main(["--config", str(cfg.path), "mail", "--check"]) == 0
    out = capsys.readouterr().out
    assert "投递模式" in out and "真发" in out and "BATRADER_MAIL_DRY_RUN=1" in out


def test_mail_test_defaults_to_dry_run(tmp_path, monkeypatch, capsys):
    """`mail --test` 不再占邮箱：默认演练落盘，要真发得显式加 --real。"""
    cfg, log = _cli(tmp_path, monkeypatch)

    assert cli.main(["--config", str(cfg.path), "mail", "--test"]) == 0
    assert log == [], "--test 默认不该连 SMTP"
    assert "演练" in capsys.readouterr().out
    assert "status=dry_run" in (tmp_path / "mail.log").read_text(encoding="utf-8")


def test_mail_real_flag_beats_env(tmp_path, monkeypatch, capsys):
    cfg, log = _cli(tmp_path, monkeypatch)
    monkeypatch.setenv(mail.DRY_RUN_ENV, "1")

    assert cli.main(["--config", str(cfg.path), "mail", "--test", "--real"]) == 0
    assert log, "显式 --real 要压过演练环境变量"
    assert "status=sent" in (tmp_path / "mail.log").read_text(encoding="utf-8")


def test_mail_send_under_dry_run_queues_without_network(tmp_path, monkeypatch, capsys):
    cfg, log = _cli(tmp_path, monkeypatch)
    monkeypatch.setenv(mail.DRY_RUN_ENV, "1")

    assert cli.main(["--config", str(cfg.path), "mail", "--send", "演练提醒",
                     "--body", "看一眼"]) == 0
    assert log == []
    out = capsys.readouterr().out
    assert json.loads(out.strip().splitlines()[-1]) == {"sent": 1, "failed": 0, "dead": 0, "pending": 0}
    assert "status=dry_run" in (tmp_path / "mail.log").read_text(encoding="utf-8")
