"""轮询式调度器：step 幂等；drop-last 已保证正确性，唤醒只负责缩短边界后的延迟。"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

from ..data.validate import interval_ms
from ..logging_setup import AuditLog
from ..notify import hooks
from .engine import PaperEngine

BOUNDARY_OFFSET_SECONDS = 20


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def next_wake(now_ts: float, interval_seconds: float, *, poll_seconds: int,
              offset_seconds: int = BOUNDARY_OFFSET_SECONDS) -> float:
    """距下次唤醒的秒数：不超过 poll_seconds，且尽量落在收盘边界后 offset 秒。"""
    phase = now_ts % interval_seconds
    to_boundary = interval_seconds - phase
    return float(min(poll_seconds, to_boundary + offset_seconds))


def run_loop(engine: PaperEngine, audit: AuditLog, *, poll_seconds: int = 300,
             max_iterations: int | None = None) -> int:
    heartbeat = Path(getattr(engine, "heartbeat_path", Path(engine.cfg.data.state_dir) / "heartbeat.json"))
    heartbeat.parent.mkdir(parents=True, exist_ok=True)
    interval_seconds = interval_ms(engine.cfg.strategy.interval) / 1000.0
    audit.event("scheduler", "start", poll_seconds=poll_seconds, mode=engine.cfg.execution.mode)

    it = 0
    while max_iterations is None or it < max_iterations:
        it += 1
        started = time.time()
        res = None
        try:
            res = engine.step()
            status = "error" if res.reason and res.reason.startswith(
                ("stale_data", "stale_live_data", "no_data", "reconcile_drift", "exchange_")
            ) else "ok"
            audit.event("scheduler", "tick", **res.to_dict(), elapsed=round(time.time() - started, 3))
        except Exception as exc:  # 调度器不能因单次异常退出
            status = "exception"
            audit.error("scheduler", f"tick 异常: {exc!r}")
            detail = f"tick 异常: {exc!r}"
        else:
            detail = res.reason or ""
        if status != "ok":
            # 沉默会被读成「没有信号」：tick 判为异常就要主动报，冷却在 hooks 里按原因去重
            hooks.alert(
                engine.cfg, mode=getattr(engine, "notify_mode", engine.cfg.execution.mode),
                reason=(detail.split(":", 1)[0] if detail else "scheduler_exception"),
                detail=detail,
            )
        heartbeat.write_text(
            f'{{"ts": "{_now()}", "iteration": {it}, "status": "{status}"}}', encoding="utf-8"
        )
        if max_iterations is not None and it >= max_iterations:
            break
        time.sleep(next_wake(time.time(), interval_seconds, poll_seconds=poll_seconds))

    audit.event("scheduler", "stop", iterations=it)
    return it
