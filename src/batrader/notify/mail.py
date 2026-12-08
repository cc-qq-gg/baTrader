"""SMTP 发信内核（移植自 quantauto/send_email.py，密钥改读 config/secrets.toml 的 [email]）。

口径与源仓库一致：显式 socket 超时 + 按退避重试 + 同主题限流 + 每条投递落日志。
默认不上抛（发不出去不能打断主流程），只有 `raise_on_error=True` 才把失败抛给调用方。
不要直接在交易进程里调用本模块：最坏 3×超时+退避≈50 秒，会吃掉调仓窗口；
调用方走 `batrader.notify.outbox.enqueue`，由独立子进程排空后才走到这里。

演练模式：设 `BATRADER_MAIL_DRY_RUN=1`（或 secrets 里 `[email] dry_run = true`）后
`_deliver` 一行都不走——信照样渲染、照样进队列、照样吃限流，完整 MIME 原文落到
`logs/mail_dryrun/`，`logs/mail.log` 记 `status=dry_run`。跑测试和验收用它，省邮箱。
判定优先级 env > 密钥 > 默认，默认是**真发**：演练开关把生产告警静音比多占一格邮箱严重得多。
"""

from __future__ import annotations

import json
import os
import re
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
DRY_RUN_ENV = "BATRADER_MAIL_DRY_RUN"
DRY_RUN_KEEP = 20            # 演练正文只留最近这么多封
_TRUTHY = {"1", "true", "yes", "on"}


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


def write_log(cfg: AppConfig, status: str, subject: str = "", error: str = "", note: str = "") -> None:
    path = log_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 时间要跟 cron/launchd 的本地时钟对得上：先取 UTC 再转本地，避免裸 now() 被判没带时区
    stamp = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    line = f"{stamp}\tstatus={status}\tsubject={subject}"
    if error:
        line += f"\terror={error}"
    if note:
        line += f"\tnote={note}"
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
    """唯一的出网口：真发只走下面这三行，演练模式下 send() 根本不会调到这里。

    失败直接抛，由 send() 决定重试几次、要不要上抛。
    用 with 才会发 QUIT 收尾：不收尾的话异常路径下 socket 会挂到进程退出。
    """
    with smtplib.SMTP_SSL(mc.server, mc.port, timeout=SMTP_TIMEOUT) as smtp_obj:
        smtp_obj.login(mc.username, mc.password)
        smtp_obj.sendmail(mc.username, [mc.receiver], message.as_string())


def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY
    return bool(value)


def dry_run_enabled(secrets: dict | None = None) -> bool:
    """这一封到底投不投递：env 说了算，其次 secrets 里的 [email] dry_run，都没写就是真发。

    env 只要存在就生效（包括 =0 / =false），所以验收脚本能强制演练、也能反过来强制真发；
    密钥那份文件是生产在用的，跑测试不该去改它。
    """
    raw = os.environ.get(DRY_RUN_ENV)
    if raw is not None:
        return _truthy(raw)
    if secrets is None:
        secrets = load_secrets()
    return _truthy((secrets.get("email") or {}).get("dry_run", False))


def dryrun_dir(cfg: AppConfig) -> Path:
    """演练正文跟着发信日志走：换日志目录时不会漏掉一处。"""
    return log_path(cfg).with_name("mail_dryrun")


def _slug(text: str, limit: int = 40) -> str:
    return re.sub(r"[^0-9A-Za-z一-鿿]+", "-", text).strip("-")[:limit] or "mail"


def _plain_preview(message) -> str:
    """把 text/plain 分片解出来：存档是 MIME 原文，读日志的人不该先去 base64 解码。"""
    for part in message.walk():
        if part.get_content_type() == "text/plain":
            raw = part.get_payload(decode=True)
            if raw:
                return raw.decode(part.get_content_charset() or "utf-8", "replace").rstrip()
    return ""


def _archive(cfg: AppConfig, mc: MailConfig, subject: str, message) -> Path:
    """把喂给 SMTP 的原文一字不动存下来，只留最近 DRY_RUN_KEEP 封。"""
    d = dryrun_dir(cfg)
    d.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).astimezone()
    path = d / f"{now:%Y%m%d-%H%M%S-%f}-{_slug(subject)}.txt"
    sections = [
        f"未投递：演练模式（{DRY_RUN_ENV}=1 或 [email] dry_run = true）",
        f"生成于       {now:%Y-%m-%d %H:%M:%S %z}",
        f"SMTP        {mc.server}:{mc.port}",
        f"发件 → 收件 {mc.username} → {mc.receiver}",
        f"主题        {subject}",
        "说明        下面这份 MIME 原文就是真发时交给 SMTP 的字节，队列与限流走的也是真路径。",
        "",
        message.as_string().rstrip(),
    ]
    preview = _plain_preview(message)
    if preview:
        sections += ["", "----- 纯文本预览（给人看的，不参与投递）-----", preview]
    path.write_text("\n".join(sections) + "\n", encoding="utf-8")
    all_files = sorted(d.glob("*.txt"))
    for old in all_files[: max(0, len(all_files) - DRY_RUN_KEEP)]:
        old.unlink()
    return path


def send(cfg: AppConfig, subject: str, content: str = "", html_content: str | None = None, *,
         raise_on_error: bool = False, secrets: dict | None = None,
         dry_run: bool | None = None) -> bool:
    """发一封信；True=已投递（演练时=已存档），False=未配置/被限流/重试后仍失败。"""
    mc = load_mail_config(secrets)
    if mc is None:
        write_log(cfg, "no_config", subject)
        return False

    now = time.time()
    if now - float(_load_recent(cfg).get(subject, 0.0)) < RATE_LIMIT_SECONDS:
        write_log(cfg, "skipped_rate_limit", subject)
        return False

    message = _build(mc, subject, content, html_content)
    if dry_run is True or (dry_run is None and dry_run_enabled(secrets)):
        # 分叉点在 _deliver 前面：渲染、限流、落盘都跟真发共用，只有出网这一步被跳过
        path = _archive(cfg, mc, subject, message)
        _mark_sent(cfg, subject, now)
        write_log(cfg, "dry_run", subject, note=path.name)
        return True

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
