"""刷新任务：补最新已收盘 bar 并重算回测，跑在独立子进程里。

为什么要子进程：`batrader serve` 是看板，交易循环是另一个进程（paper/live --loop）。
重算本身只要 1 秒左右，但放在 serve 进程里会抢 GIL 和事件循环，放在交易进程里更糟；
独立子进程既不阻塞页面请求，也不与调度器共享解释器。

并发用 data/state/refresh.json 这把锁串行化：重复点击只会等，不会堆进程；
锁里的 pid 已死、或 started_at 超过 STALE_SECONDS，都视为卡死并允许重新起一个。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from ..config import load_config
from ..data.pipeline import fetch_recent, load_panel
from ..data.store import read_json
from ..logging_setup import AuditLog
from ..strategy.backtest import run_and_save

LOCK_NAME = "refresh.json"
STALE_SECONDS = 900.0


def lock_path(cfg) -> Path:
    return Path(cfg.data.state_dir) / LOCK_NAME


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, TypeError, ValueError):
        return False
    except PermissionError:
        return True
    return True


def _write_lock(cfg, **fields) -> dict:
    path = lock_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"updated_at": _now(), **fields}
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return data


def status(cfg) -> dict:
    lock = read_json(lock_path(cfg), default={}) or {}
    running = lock.get("status") == "running" and _pid_alive(lock.get("pid"))
    if running and lock.get("started_at"):
        started = datetime.fromisoformat(lock["started_at"])
        running = (datetime.now(timezone.utc) - started).total_seconds() <= STALE_SECONDS
    return {**lock, "running": bool(running)}


def start(cfg) -> dict:
    current = status(cfg)
    if current["running"]:
        return {"ok": False, "reason": "already_running", "pid": current.get("pid")}
    started = _now()
    proc = subprocess.Popen(
        [sys.executable, "-m", "batrader.web.refresh", str(cfg.path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    _write_lock(cfg, status="running", pid=proc.pid, started_at=started)
    return {"ok": True, "pid": proc.pid, "started_at": started}


def run(cfg_path) -> int:
    """子进程入口：补数失败也要用现有数据重算，绝不把旧的 result.json 弄丢。"""
    cfg = load_config(cfg_path)
    audit = AuditLog(cfg.logging.dir)
    fetch_error = None
    try:
        report = fetch_recent(cfg, audit)
        bad = [s for s, r in (report or {}).items() if isinstance(r, dict) and not r.get("ok")]
        if bad:
            fetch_error = f"补数部分失败: {','.join(bad)}"
    except Exception as exc:
        fetch_error = f"补数失败: {exc!r}"
        audit.event("error", "refresh_fetch_failed", error=fetch_error)

    try:
        payload = run_and_save(cfg, load_panel(cfg))
        main = payload["main"]
        result = {
            "status": "ok",
            "bars": main["bars"],
            "last": main["last"],
            "total": main["total"],
            "cost_bps": main["cost_bps"],
        }
    except Exception as exc:
        result = {"status": "error", "error": f"{exc!r}"}
        audit.event("error", "refresh_backtest_failed", error=result["error"])
    if fetch_error:
        result["fetch_error"] = fetch_error

    audit.event("signal", "refresh_done", **result)
    _write_lock(cfg, status=result["status"], pid=os.getpid(), started_at=_now(),
                finished_at=_now(), **{k: v for k, v in result.items() if k != "status"})
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(run(Path(sys.argv[1])))
