"""刷新任务：只吃本地已合并的行情重算回测，跑在独立子进程里。

取数归 live 一个进程：看板点「刷新」只把 live 已经落盘/交接的数据重新合成一次，
绝不自己去连交易所，否则页面和交易会各抓一份、口径还可能对不上。

为什么要子进程：`batrader serve` 是看板，重算本身只要 1 秒左右，但放在 serve
进程里会抢 GIL 和事件循环；独立子进程既不阻塞页面请求，也不与调度器共享解释器。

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
from ..data import build
from ..data.pipeline import load_panel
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
    """子进程入口：从 live 交接/已合并的本地行情重算，失败也不碰旧 result.json。"""
    cfg = load_config(cfg_path)
    audit = AuditLog(cfg.logging.dir)
    try:
        result = build.build_once(cfg, audit)
        if result.get("status") == "skipped" and result.get("reason") == "no_handoff":
            # 没有 live 交接时仍要能修页面：直接吃已合并的 CSV 重算，不连交易所
            payload = run_and_save(cfg, load_panel(cfg))
            main = payload.get("main") or {}
            result = {"status": "ok", "reason": "rebuilt_from_klines",
                      "bars": main.get("bars"), "last": main.get("last"),
                      "total": main.get("total"), "cost_bps": main.get("cost_bps")}
    except Exception as exc:
        result = {"status": "error", "error": f"{exc!r}"}
        audit.event("error", "refresh_build_failed", error=result["error"])
    build.write_status(cfg, result)

    audit.event("signal", "refresh_done", **result)
    # 只把摘要写进锁：build 的耗时字段会和时间戳撞名，merged 明细也不该塞进轮询响应
    summary = {k: result[k] for k in ("reason", "error", "bars", "last", "total", "cost_bps")
               if k in result}
    _write_lock(cfg, status=result["status"], pid=os.getpid(), started_at=_now(),
                finished_at=_now(), **summary)
    return 0 if result["status"] in ("ok", "skipped") else 1


if __name__ == "__main__":
    raise SystemExit(run(Path(sys.argv[1])))
