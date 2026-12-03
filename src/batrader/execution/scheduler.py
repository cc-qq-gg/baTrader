"""轮询式调度器：step 幂等，轮询天然对齐 4h 收盘，不需要精确 sleep 到边界。"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

from ..logging_setup import AuditLog
from .engine import PaperEngine


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run_loop(engine: PaperEngine, audit: AuditLog, *, poll_seconds: int = 300,
             max_iterations: int | None = None) -> int:
    heartbeat = Path(getattr(engine, "heartbeat_path", Path(engine.cfg.data.state_dir) / "heartbeat.json"))
    heartbeat.parent.mkdir(parents=True, exist_ok=True)
    audit.event("scheduler", "start", poll_seconds=poll_seconds, mode=engine.cfg.execution.mode)

    it = 0
    while max_iterations is None or it < max_iterations:
        it += 1
        started = time.time()
        try:
            res = engine.step()
            status = "error" if res.reason and res.reason.startswith(
                ("stale_data", "stale_live_data", "no_data", "reconcile_drift", "exchange_")
            ) else "ok"
            audit.event("scheduler", "tick", **res.to_dict(), elapsed=round(time.time() - started, 3))
        except Exception as exc:  # 调度器不能因单次异常退出
            status = "exception"
            audit.error("scheduler", f"tick 异常: {exc!r}")
        heartbeat.write_text(
            f'{{"ts": "{_now()}", "iteration": {it}, "status": "{status}"}}', encoding="utf-8"
        )
        if max_iterations is not None and it >= max_iterations:
            break
        time.sleep(poll_seconds)

    audit.event("scheduler", "stop", iterations=it)
    return it
