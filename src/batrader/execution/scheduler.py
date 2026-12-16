"""轮询式调度器：step 幂等；drop-last 已保证正确性，唤醒只负责缩短边界后的延迟。

循环启动前先抢 proclock 的独占锁：pm2 autorestart 与新起的进程短暂重叠是常态，
那个窗口里两个进程都对着同一个交易所下单，幂等的 step 也救不了（各自读到同一份
未更新的 last_bar）。拿不到锁就抛 Busy 让进程退出，比双开安全得多。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from ..data.validate import interval_ms
from ..logging_setup import AuditLog
from ..notify import hooks
from . import proclock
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
    retry_seconds = int(getattr(engine.cfg.execution, "live_freshness_retry_seconds", 30))
    retry_limit = int(getattr(engine.cfg.execution, "live_freshness_retries", 3))
    retry_used = 0

    try:
        held = proclock.acquire_for(engine)
    except proclock.Busy as exc:
        # 拒绝启动也要留痕，否则当天为什么没交易只能靠猜
        audit.error("scheduler", f"启动被拒: {exc}")
        raise
    audit.event("scheduler", "start", poll_seconds=poll_seconds, mode=engine.cfg.execution.mode,
                lock=held.path.name, pid=held.pid)

    it = 0
    try:
        while max_iterations is None or it < max_iterations:
            it += 1
            started = time.time()
            res = None
            try:
                res = engine.step()
                if res.reason and res.reason.startswith("data_only"):
                    status = "data_only"
                elif res.reason and res.reason.startswith(
                    ("stale_data", "stale_live_data", "symbol_not_ready", "no_data",
                     "reconcile_drift", "exchange_", "pending_order", "order_rejected")
                ):
                    status = "error"
                else:
                    status = "ok"
                audit.event("scheduler", "tick", **res.to_dict(), elapsed=round(time.time() - started, 3))
            except Exception as exc:  # 调度器不能因单次异常退出
                status = "exception"
                audit.error("scheduler", f"tick 异常: {exc!r}")
                detail = f"tick 异常: {exc!r}"
            else:
                detail = res.reason or ""
            if status not in ("ok", "data_only"):
                # 沉默会被读成「没有信号」：tick 判为异常就要主动报，冷却在 hooks 里按原因去重
                hooks.alert(
                    engine.cfg, mode=getattr(engine, "notify_mode", engine.cfg.execution.mode),
                    reason=(detail.split(":", 1)[0] if detail else "scheduler_exception"),
                    detail=detail,
                )
            # 看板只读这一个文件判断「还活不活、卡在哪个标的」：mode/detail/逐标的末根都要带上
            beat = {
                "ts": _now(),
                "iteration": it,
                "status": status,
                "mode": str(getattr(engine.cfg.execution, "mode", "")),
                "detail": detail,
                "symbols": getattr(engine, "symbol_last", None) or {},
            }
            heartbeat.write_text(json.dumps(beat, ensure_ascii=False), encoding="utf-8")
            if max_iterations is not None and it >= max_iterations:
                break
            waiting = detail.startswith("symbol_not_ready")
            if waiting and retry_seconds > 0 and retry_used < retry_limit:
                retry_used += 1
                time.sleep(float(retry_seconds))
            else:
                if not waiting:
                    retry_used = 0
                time.sleep(next_wake(time.time(), interval_seconds, poll_seconds=poll_seconds))
    finally:
        # pm2 stop / Ctrl-C 走的是异常路径：不显式释放的话 traceback 会拽住这帧，
        # 锁要到解释器回收 fd 才断，重启窗口里就可能被自己的旧锁挡在门外
        held.release()

    audit.event("scheduler", "stop", iterations=it)
    return it
