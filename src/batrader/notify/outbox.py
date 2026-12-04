"""发信队列：交易进程只落盘，独立子进程排空，SMTP 的超时与重试全部关在这条线后面。

目录即状态：`pending/` 待发、`sending/` 已被某个排空进程认领、`dead/` 重试到上限的死信。
认领靠 `os.rename` 的原子性（pending→sending 只有一个进程能成功），所以两个排空进程
同时跑也不会重发同一封信；drainer.json 只是省得随手多起进程，不承担正确性。
落盘一律 tmp + `os.replace`，排空进程永远读不到半截文件。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ..config import AppConfig, load_config, load_secrets
from . import mail

MAX_ATTEMPTS = 5
SENDING_STALE_SECONDS = 1800.0    # 认领后超过半小时没动静，视为排空进程已死，回收重发
DRAIN_STALE_SECONDS = 900.0       # drainer.json 里这个时长之外不再认为有进程在排空
DRAIN_LIMIT = 20                  # 一次最多发这么多封，剩下的等下次唤醒


def outbox_dir(cfg: AppConfig) -> Path:
    """队列跟其余运行时状态同目录（data/state），天然落在 .gitignore 的 /data/ 里。"""
    return Path(cfg.data.state_dir) / "outbox"


def stage_dir(cfg: AppConfig, stage: str) -> Path:
    path = outbox_dir(cfg) / stage
    path.mkdir(parents=True, exist_ok=True)
    return path


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _slug(text: str, limit: int = 24) -> str:
    return re.sub(r"[^0-9A-Za-z一-鿿]+", "-", text).strip("-")[:limit] or "mail"


def _atomic_write(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, TypeError, ValueError):
        return False
    except PermissionError:
        return True
    return True


def enqueue(cfg: AppConfig, kind: str, subject: str, body: str = "",
            html: str | None = None, *, secrets: dict | None = None) -> Path | None:
    """把一封信放进队列；没配邮箱就返回 None，任何情况下都不联网、不抛异常。"""
    if mail.load_mail_config(secrets) is None:
        mail.write_log(cfg, "skipped_no_config", subject)
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    name = f"{stamp}-{_slug(kind)}-{_slug(subject)}-{uuid.uuid4().hex[:6]}.json"
    path = stage_dir(cfg, "pending") / name
    _atomic_write(path, {
        "id": path.stem,
        "kind": kind,
        "subject": subject,
        "body": body,
        "html": html,
        "created_at": _now_iso(),
        "attempts": 0,
        "last_error": None,
    })
    mail.write_log(cfg, "queued", subject)
    return path


def claim(pending_path: Path) -> Path | None:
    """pending → sending：抢到返回 sending 里的路径，被别人抢走返回 None。"""
    dest = pending_path.parent.parent / "sending" / pending_path.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(pending_path, dest)
    except OSError:
        return None
    return dest


def _reclaim_stale(cfg: AppConfig) -> None:
    pending, sending = stage_dir(cfg, "pending"), stage_dir(cfg, "sending")
    now = time.time()
    for path in sending.glob("*.json"):
        if now - path.stat().st_mtime > SENDING_STALE_SECONDS:
            try:
                os.rename(path, pending / path.name)
            except OSError:
                pass


def _dispose(cfg: AppConfig, claimed: Path, record: dict, error: str) -> str:
    """发完/失败后的收尾：成功删掉，失败按次数决定回队还是进死信。返回计数名。"""
    record["attempts"] = int(record.get("attempts", 0)) + 1
    record["last_error"] = error
    record["updated_at"] = _now_iso()
    stage = "dead" if record["attempts"] >= MAX_ATTEMPTS else "pending"
    if stage == "pending":
        _atomic_write(stage_dir(cfg, "pending") / claimed.name, record)
    else:
        _atomic_write(stage_dir(cfg, "dead") / claimed.name, record)
    claimed.unlink(missing_ok=True)
    return stage


def drain(cfg: AppConfig, *, secrets: dict | None = None, limit: int = DRAIN_LIMIT) -> dict:
    """排空队列：一封封发，失败的留在队列里等下次唤醒。"""
    counts = {"sent": 0, "failed": 0, "dead": 0}
    if mail.load_mail_config(secrets) is None:
        mail.write_log(cfg, "drain_skipped_no_config")
        return counts
    _reclaim_stale(cfg)
    pending = stage_dir(cfg, "pending")
    for path in sorted(pending.glob("*.json"))[:limit]:
        claimed = claim(path)
        if claimed is None:
            continue
        try:
            record = json.loads(claimed.read_text(encoding="utf-8"))
            ok = mail.send(cfg, record.get("subject", ""), record.get("body", ""),
                           record.get("html"), secrets=secrets)
            error = "" if ok else "send_failed"
        except Exception as exc:  # noqa: BLE001 —— 坏文件/依赖异常都不能让排空进程中断
            record, ok, error = {}, False, f"{type(exc).__name__}: {exc}"
        if ok:
            claimed.unlink(missing_ok=True)
            counts["sent"] += 1
            continue
        stage = _dispose(cfg, claimed, record, error)
        counts["dead" if stage == "dead" else "failed"] += 1
    return counts


def status(cfg: AppConfig) -> dict:
    lock = _read_lock(cfg)
    return {
        "pending": len(list(stage_dir(cfg, "pending").glob("*.json"))),
        "sending": len(list(stage_dir(cfg, "sending").glob("*.json"))),
        "dead": len(list(stage_dir(cfg, "dead").glob("*.json"))),
        "running": _drainer_running(lock),
    }


def _lock_path(cfg: AppConfig) -> Path:
    return outbox_dir(cfg) / "drainer.json"


def _read_lock(cfg: AppConfig) -> dict:
    try:
        return json.loads(_lock_path(cfg).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _drainer_running(lock: dict) -> bool:
    if lock.get("status") != "running" or not _pid_alive(lock.get("pid")):
        return False
    started = lock.get("started_at")
    if not started:
        return True
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(started)
    except ValueError:
        return False
    return age.total_seconds() <= DRAIN_STALE_SECONDS


def spawn_drain(cfg: AppConfig) -> dict:
    """起一个独立子进程排空队列；已有存活 drainer 就只回 already_running。"""
    lock = _read_lock(cfg)
    if _drainer_running(lock):
        return {"ok": False, "reason": "already_running", "pid": lock.get("pid")}
    proc = subprocess.Popen(
        [sys.executable, "-m", "batrader.notify.outbox", str(cfg.path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    started = _now_iso()
    _atomic_write(_lock_path(cfg), {"status": "running", "pid": proc.pid, "started_at": started})
    return {"ok": True, "pid": proc.pid, "started_at": started}


def run(cfg_path) -> int:
    """子进程入口：`python -m batrader.notify.outbox <config/strategy.toml>`。"""
    cfg = load_config(cfg_path)
    result = drain(cfg, secrets=load_secrets())
    _atomic_write(
        _lock_path(cfg),
        {"status": "idle", "pid": os.getpid(), "started_at": _now_iso(), "finished_at": _now_iso(), **result},
    )
    return 0 if result["failed"] == 0 and result["dead"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(run(Path(sys.argv[1])))
