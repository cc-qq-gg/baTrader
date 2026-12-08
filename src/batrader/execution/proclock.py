"""交易进程独占锁：同一台机器上只允许一个进程驱动同类下单。

为什么用 flock 而不是「锁文件 + pid 探活」：
- 进程被 SIGKILL（pm2 delete / OOM / 断电后重启）后内核自动释放锁，不需要谁去删文件；
- pid 会被复用，探活一旦误判成「还活着」，实盘就永久拒绝启动，比双开更难发现；
- 检查和获取之间没有竞态窗口，不用处理「两个进程同时认定锁是陈旧的」。

代价：flock 只在本地文件系统上可靠（NFS 上的语义历史上不可信）。data/state 在项目本地盘，
可以接受；跨机器互斥得换 ZooKeeper 一类的外部仲裁，那超出了本项目的部署形态。
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
from datetime import datetime, timezone
from pathlib import Path


class Busy(RuntimeError):
    """锁被另一个活着的进程持有。"""

    def __init__(self, path: Path, *, pid: int | None, kind: str):
        self.path = Path(path)
        self.pid = pid
        self.kind = kind
        who = f"pid {pid}" if pid else "另一个进程"
        super().__init__(
            f"{kind} 交易进程已在运行（{who}，锁 {self.path.name}）；"
            "两个进程同时下单会造成双倍仓位，先确认那一个是否还在跑"
        )


class HeldLock:
    """持有一个 flock 句柄。不删锁文件：锁的真相在内核里，删文件只会给竞争留窗口。"""

    def __init__(self, path: Path, kind: str, fh):
        self.path = path
        self.kind = kind
        self.started_at = _now()
        self._fh = fh

    @property
    def pid(self) -> int:
        return os.getpid()

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()

    def __enter__(self) -> "HeldLock":
        return self

    def __exit__(self, *exc) -> bool:
        self.release()
        return False


def lock_path(cfg, kind: str) -> Path:
    return Path(cfg.data.state_dir) / f"{kind}.lock"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def holder(cfg, kind: str) -> dict | None:
    """锁文件里最后一次成功写入的持有者信息；锁已释放时这是过期数据，别当存活依据。"""
    try:
        raw = lock_path(cfg, kind).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def acquire(cfg, kind: str) -> HeldLock:
    path = lock_path(cfg, kind)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        fh.close()
        if exc.errno not in (errno.EACCES, errno.EAGAIN):
            raise
        info = holder(cfg, kind) or {}
        raise Busy(path, pid=info.get("pid"), kind=kind) from exc

    payload = {"pid": os.getpid(), "kind": kind, "started_at": _now()}
    fh.seek(0)
    fh.truncate()
    fh.write(json.dumps(payload, ensure_ascii=False, indent=2))
    fh.flush()
    return HeldLock(path, kind, fh)


@contextlib.contextmanager
def hold(cfg, kind: str):
    held = acquire(cfg, kind)
    try:
        yield held
    finally:
        held.release()


def kind_of(engine) -> str:
    """锁的粒度跟引擎走：paper / live / live-dryrun 各写各的 state，可以并存。"""
    return str(getattr(engine, "lock_kind", None) or engine.cfg.execution.mode)


def acquire_for(engine) -> HeldLock:
    return acquire(engine.cfg, kind_of(engine))


@contextlib.contextmanager
def hold_for(engine):
    with hold(engine.cfg, kind_of(engine)) as held:
        yield held
