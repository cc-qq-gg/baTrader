from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from batrader.execution import scheduler
from batrader.logging_setup import AuditLog

FOUR_H = 4 * 3600


def _ts(text: str) -> float:
    return pd.Timestamp(text, tz="UTC").timestamp()


def test_next_wake_snaps_just_after_boundary():
    assert scheduler.next_wake(_ts("2026-12-04 03:59:50"), FOUR_H, poll_seconds=300) == pytest.approx(30)


def test_next_wake_polls_between_boundaries():
    assert scheduler.next_wake(_ts("2026-12-04 03:00:00"), FOUR_H, poll_seconds=300) == pytest.approx(300)


def test_next_wake_at_boundary_waits_for_next_one():
    assert scheduler.next_wake(_ts("2026-12-04 04:00:00"), FOUR_H, poll_seconds=300) == pytest.approx(300)


def test_run_loop_sleeps_to_boundary_offset(tmp_path, monkeypatch):
    cfg = SimpleNamespace(
        strategy=SimpleNamespace(interval="4h"),
        data=SimpleNamespace(state_dir=tmp_path / "state"),
        execution=SimpleNamespace(mode="paper"),
    )

    class Res:
        reason = None

        def to_dict(self):
            return {}

    class Engine:
        def __init__(self):
            self.cfg = cfg

        def step(self):
            return Res()

    sleeps: list[float] = []
    monkeypatch.setattr(scheduler.time, "time", lambda: _ts("2026-12-04 03:59:50"))
    monkeypatch.setattr(scheduler.time, "sleep", lambda s: sleeps.append(s))

    scheduler.run_loop(Engine(), AuditLog(tmp_path / "logs"), poll_seconds=300, max_iterations=2)

    assert sleeps == [pytest.approx(30)]
