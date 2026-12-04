"""日志：滚动应用日志 + JSONL 审计流水（每个环节可回溯）。"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_run_id(prefix: str = "run") -> str:
    return f"{prefix}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"


def setup_app_logger(log_dir: Path, level: str = "INFO", name: str = "batrader") -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(name)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False
    if logger.handlers:
        return logger

    fh = RotatingFileHandler(log_dir / "batrader.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(logging.Formatter(_FORMAT))
    sh = logging.StreamHandler()
    sh.setFormatter(logging.Formatter(_FORMAT))
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


class AuditLog:
    """按天分文件写 JSONL，一行一个事件，机器可读。

    记录阶段（stage）建议值：fetch / clean / validate / signal / order / fill / reconcile / error。
    """

    def __init__(self, log_dir: Path, run_id: str | None = None, echo: logging.Logger | None = None):
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id or new_run_id()
        self.echo = echo
        self.seq = 0

    def _path(self) -> Path:
        return self.log_dir / f"audit-{datetime.now(timezone.utc):%Y%m%d}.jsonl"

    def event(self, stage: str, event: str, *, durable: bool = True, **payload: Any) -> dict:
        self.seq += 1
        rec = {
            "ts": utc_now_iso(),
            "run_id": self.run_id,
            "seq": self.seq,
            "stage": stage,
            "event": event,
        }
        rec.update(_jsonable(payload))
        with self._path().open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            fh.flush()
            if durable:
                os.fsync(fh.fileno())
        if self.echo is not None:
            self.echo.info("%s/%s %s", stage, event, json.dumps(_jsonable(payload), ensure_ascii=False, default=str))
        return rec

    def error(self, stage: str, message: str, **payload: Any) -> dict:
        return self.event(stage, "error", message=message, **payload)


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, Path):
        return str(obj)
    return obj


def tail_audit(log_dir: Path, limit: int = 50) -> list[dict]:
    """读取最近 limit 条审计事件（跨天文件，按写入顺序）。"""
    files = sorted(Path(log_dir).glob("audit-*.jsonl"))
    rows: list[dict] = []
    for f in files:
        try:
            with f.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        rows.append({"ts": "", "stage": "audit", "event": "corrupt_line", "raw": line[:200]})
        except OSError:
            continue
    return rows[-limit:]
