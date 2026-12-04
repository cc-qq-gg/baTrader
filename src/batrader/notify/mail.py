"""SMTP 发信内核（移植自 quantauto/send_email.py，密钥改读 config/secrets.toml 的 [email]）。

口径与源仓库一致：显式 socket 超时 + 按退避重试 + 同主题限流 + 每条投递落日志。
默认不上抛（发不出去不能打断主流程），只有 `raise_on_error=True` 才把失败抛给调用方。
不要直接在交易进程里调用本模块：最坏 3×超时+退避≈50 秒，会吃掉调仓窗口；
调用方走 `batrader.notify.outbox.enqueue`，由独立子进程排空后才走到这里。
"""

from __future__ import annotations

import json
import os
import smtplib
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from ..config import AppConfig, load_secrets

SMTP_TIMEOUT = 15.0          # 163 的 SSL 建连偶尔要 8s，系统默认无限等会把窗口拖死
SMTP_ATTEMPTS = 3            # 信号一天就那么几次，抖一下就丢掉一整段
SMTP_BACKOFF = (2.0, 4.0)    # 够短，不把发信拖出调仓窗口
RATE_LIMIT_SECONDS = 1800.0  # 同一主题半小时内只发一次


@dataclass(frozen=True)
class MailConfig:
    server: str
    port: int
    username: str
    password: str
    receiver: str


def load_mail_config(secrets: dict | None = None) -> MailConfig | None:
    """secrets 省略时现读 config/secrets.toml；缺字段、占位值或 enabled=false 一律返回 None。"""
    if secrets is None:
        secrets = load_secrets()
    section = secrets.get("email") or {}
    if not section or section.get("enabled", True) is False:
        return None
    server = str(section.get("smtp_server", "")).strip()
    username = str(section.get("username", "")).strip()
    password = str(section.get("password", "")).strip()
    receiver = str(section.get("receiver", "")).strip()
    if not (server and username and password and receiver):
        return None
    if "REPLACE_ME" in (username, password, receiver):
        return None
    try:
        port = int(section.get("smtp_port", 465))
    except (TypeError, ValueError):
        return None
    return MailConfig(server=server, port=port, username=username, password=password, receiver=receiver)


def log_path(cfg: AppConfig) -> Path:
    return Path(cfg.logging.dir) / "mail.log"


def write_log(cfg: AppConfig, status: str, subject: str = "", error: str = "") -> None:
    path = log_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 时间要跟 cron/launchd 的本地时钟对得上：先取 UTC 再转本地，避免裸 now() 被判没带时区
    stamp = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    line = f"{stamp}\tstatus={status}\tsubject={subject}"
    if error:
        line += f"\terror={error}"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _recent_path(cfg: AppConfig) -> Path:
    return log_path(cfg).with_name("mail_recent.json")


def _load_recent(cfg: AppConfig) -> dict:
    try:
        data = json.loads(_recent_path(cfg).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _mark_sent(cfg: AppConfig, subject: str, now: float) -> None:
    """限流状态必须落盘：排空进程每次都是新解释器，内存缓存等于没有。"""
    recent = {k: v for k, v in _load_recent(cfg).items() if now - float(v) < RATE_LIMIT_SECONDS}
    recent[subject] = now
    path = _recent_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(recent, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _build(mc: MailConfig, subject: str, content: str, html_content: str | None):
    """带 HTML 时发 multipart/alternative：客户端优先渲染 HTML，纯文本兜底
    （手机邮箱是比例字体，纯文本的空格对齐会塌）。
    """
    if html_content:
        message = MIMEMultipart("alternative")
        message.attach(MIMEText(content, "plain", "utf-8"))
        message.attach(MIMEText(html_content, "html", "utf-8"))
    else:
        message = MIMEText(content, "plain", "utf-8")
    message["From"] = Header(f"<{mc.username}>")
    message["To"] = Header(mc.receiver, "utf-8")
    message["Subject"] = Header(subject, "utf-8")
    return message


def _deliver(mc: MailConfig, message) -> None:
    """一次完整投递，失败直接抛，由 send() 决定重试几次、要不要上抛。

    用 with 才会发 QUIT 收尾：不收尾的话异常路径下 socket 会挂到进程退出。
    """
    with smtplib.SMTP_SSL(mc.server, mc.port, timeout=SMTP_TIMEOUT) as smtp_obj:
        smtp_obj.login(mc.username, mc.password)
        smtp_obj.sendmail(mc.username, [mc.receiver], message.as_string())


def send(cfg: AppConfig, subject: str, content: str = "", html_content: str | None = None, *,
         raise_on_error: bool = False, secrets: dict | None = None) -> bool:
    """发一封信；True=已投递，False=未配置/被限流/重试后仍失败。"""
    mc = load_mail_config(secrets)
    if mc is None:
        write_log(cfg, "no_config", subject)
        return False

    now = time.time()
    if now - float(_load_recent(cfg).get(subject, 0.0)) < RATE_LIMIT_SECONDS:
        write_log(cfg, "skipped_rate_limit", subject)
        return False

    message = _build(mc, subject, content, html_content)
    error: Exception | None = None
    for attempt in range(SMTP_ATTEMPTS):
        try:
            _deliver(mc, message)
        except (smtplib.SMTPException, OSError) as exc:  # socket/ssl 异常都是 OSError 子类
            error = exc
            if attempt + 1 < SMTP_ATTEMPTS:
                time.sleep(SMTP_BACKOFF[min(attempt, len(SMTP_BACKOFF) - 1)])
            continue
        _mark_sent(cfg, subject, now)
        write_log(cfg, "sent", subject)
        return True

    write_log(cfg, "send_error", subject, f"{type(error).__name__}: {error}")
    if raise_on_error:
        raise RuntimeError(f"邮件发送失败（重试 {SMTP_ATTEMPTS} 次）：{error}") from error
    return False
