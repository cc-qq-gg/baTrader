"""交易进程独占锁：pm2 autorestart 或手工二次启动绝不能让两个进程同时下单。

锁的语义按「同一个 kind 只允许一个活着的持有者」来测，不测具体实现；
唯一测到实现的是「持有者被强杀后不需要人工清锁」——那是选 flock 而不是
「锁文件 + pid 探活」的原因：pid 会被复用，误判成「还活着」就永久拒绝启动。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from batrader import cli
from batrader.execution import proclock, scheduler
from batrader.logging_setup import AuditLog


def _cfg(tmp_path, mode="paper"):
    return SimpleNamespace(
        data=SimpleNamespace(state_dir=tmp_path / "state"),
        execution=SimpleNamespace(mode=mode),
        strategy=SimpleNamespace(interval="4h"),
    )


def test_acquire_records_the_holder(tmp_path):
    held = proclock.acquire(_cfg(tmp_path), "live")
    try:
        raw = json.loads(proclock.lock_path(_cfg(tmp_path), "live").read_text(encoding="utf-8"))
        assert raw["pid"] == os.getpid()
        assert raw["kind"] == "live"
        assert raw["started_at"]
    finally:
        held.release()


def test_second_acquire_is_busy_with_holder_details(tmp_path):
    cfg = _cfg(tmp_path, mode="live")
    held = proclock.acquire(cfg, "live")
    try:
        with pytest.raises(proclock.Busy) as exc:
            proclock.acquire(cfg, "live")
        assert exc.value.pid == os.getpid()
        assert exc.value.kind == "live"
        text = str(exc.value)
        assert "live" in text and str(os.getpid()) in text, "报错要能直接看出是谁占着"
    finally:
        held.release()


def test_release_frees_the_lock(tmp_path):
    cfg = _cfg(tmp_path)
    proclock.acquire(cfg, "paper").release()
    again = proclock.acquire(cfg, "paper")
    again.release()


def test_the_context_manager_releases_even_when_the_body_raises(tmp_path):
    cfg = _cfg(tmp_path)
    with pytest.raises(RuntimeError):
        with proclock.hold(cfg, "paper"):
            raise RuntimeError("boom")
    proclock.acquire(cfg, "paper").release()


def test_paper_and_live_do_not_block_each_other(tmp_path):
    """纸面和实盘写的是不同 state 文件，可以并存；只挡同类。"""
    cfg = _cfg(tmp_path)
    a = proclock.acquire(cfg, "paper")
    b = proclock.acquire(cfg, "live")
    assert proclock.holder(cfg, "paper")["pid"] == os.getpid()
    a.release()
    b.release()


def test_dry_run_lock_is_separate_from_real_live(tmp_path):
    cfg = _cfg(tmp_path)
    a = proclock.acquire(cfg, "live")
    b = proclock.acquire(cfg, "live-dryrun")
    a.release()
    b.release()


def test_a_killed_holder_does_not_leave_a_lock_behind(tmp_path):
    """进程被 SIGKILL 之后必须能立刻重启，不需要谁去删锁文件。"""
    cfg = _cfg(tmp_path)
    code = (
        "import sys;"
        "from types import SimpleNamespace;"
        "from batrader.execution import proclock;"
        f"cfg = SimpleNamespace(data=SimpleNamespace(state_dir=Path({str(tmp_path / 'state')!r})));"
        "held = proclock.acquire(cfg, 'live');"
        "print('HELD', flush=True);"
        "sys.stdin.read()"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", "from pathlib import Path;" + code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "HELD"
        with pytest.raises(proclock.Busy):
            proclock.acquire(cfg, "live")
        proc.kill()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
    held = proclock.acquire(cfg, "live")
    held.release()


class _Res:
    reason = None
    skipped = False
    processed = 0
    fills: list = []

    def to_dict(self):
        return {"processed": self.processed, "fills": self.fills}


class _Engine:
    """只记录有没有被 step 过，锁拦住时 step 必须一次都不跑。"""

    lock_kind = "live"

    def __init__(self, cfg):
        self.cfg = cfg
        self.steps = 0

    def step(self):
        self.steps += 1
        return _Res()


def _sleep_nothing(monkeypatch):
    monkeypatch.setattr(scheduler.time, "sleep", lambda _s: None)


def test_run_loop_refuses_to_start_while_another_process_holds_the_lock(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, mode="live")
    _sleep_nothing(monkeypatch)
    engine = _Engine(cfg)
    held = proclock.acquire(cfg, "live")
    try:
        with pytest.raises(proclock.Busy):
            scheduler.run_loop(engine, AuditLog(tmp_path / "logs"), poll_seconds=300, max_iterations=3)
        assert engine.steps == 0, "拿不到锁就不该处理过任何一根 bar"
    finally:
        held.release()


def test_run_loop_gives_the_lock_back_when_it_stops(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, mode="live")
    _sleep_nothing(monkeypatch)
    scheduler.run_loop(_Engine(cfg), AuditLog(tmp_path / "logs"), poll_seconds=300, max_iterations=2)
    held = proclock.acquire(cfg, "live")
    held.release()


def test_run_loop_gives_the_lock_back_when_it_is_interrupted(tmp_path, monkeypatch):
    """pm2 stop 发的是 SIGINT，Ctrl-C 也算：循环被掀翻时锁必须在 finally 里交出去。"""
    cfg = _cfg(tmp_path, mode="live")
    _sleep_nothing(monkeypatch)

    class Interrupted(_Engine):
        def step(self):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        scheduler.run_loop(Interrupted(cfg), AuditLog(tmp_path / "logs"), poll_seconds=300)
    held = proclock.acquire(cfg, "live")
    held.release()


def test_run_loop_lock_name_follows_the_engine(tmp_path, monkeypatch):
    """engine.lock_kind 决定锁名：paper 引擎不能去抢 live 的锁。"""
    cfg = _cfg(tmp_path)
    engine = _Engine(cfg)
    engine.lock_kind = "paper"
    _sleep_nothing(monkeypatch)
    other = proclock.acquire(cfg, "live")
    try:
        scheduler.run_loop(engine, AuditLog(tmp_path / "logs"), poll_seconds=300, max_iterations=1)
    finally:
        other.release()
    assert proclock.lock_path(cfg, "paper").exists()


def test_main_turns_busy_into_a_clear_exit_code(monkeypatch, capsys):
    def busy(args):
        raise proclock.Busy(Path("/tmp/live.lock"), pid=4242, kind="live")

    monkeypatch.setattr(cli, "cmd_live", busy)
    assert cli.main(["live", "--loop"]) == 3
    err = capsys.readouterr().err
    assert "4242" in err and "live" in err


def test_cmd_live_holds_the_lock_while_it_steps(tmp_path, monkeypatch):
    """单步（cron 每分钟一次那种）也要在锁里跑，否则和 --loop 撞上就是双倍下单。"""
    cfg = _cfg(tmp_path, mode="live")
    observed = {}

    class FakeEngine:
        cfg = None
        lock_kind = "live"

        def __init__(self, *a, **kw):
            self.cfg = cfg

        def step(self):
            try:
                probe = proclock.acquire(self.cfg, "live")
            except proclock.Busy as exc:
                observed["busy"] = exc.pid
            else:
                observed["busy"] = None
                probe.release()
            return _Res()

        def load(self):
            return None

    monkeypatch.setattr(cli, "_ctx", lambda args: (cfg, SimpleNamespace(info=lambda *a: None), None))
    monkeypatch.setattr(cli, "load_secrets", lambda *a, **kw: {})
    monkeypatch.setattr(cli, "has_binance_credentials", lambda secrets: True)
    monkeypatch.setattr(cli, "BinanceExchange", lambda *a, **kw: object())
    monkeypatch.setattr(cli, "LiveEngine", FakeEngine)
    monkeypatch.setenv("BATRADER_ALLOW_MAINNET", "1")

    args = SimpleNamespace(config=str(tmp_path / "strategy.toml"), reset=False, sync=False,
                           reconcile=False, loop=False, dry_run=True, mainnet=True, poll=0,
                           iterations=1)
    assert cli.cmd_live(args) == 0
    assert observed["busy"] == os.getpid(), "step 期间锁必须在这个进程手上"
