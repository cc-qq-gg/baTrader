"""调度心跳要够看板判断「进程活着 + 每个标的到哪根 bar」。

只写 ts/status 时，页面只能知道进程跑过，无法解释「BTC 已收盘、ETH 还落后」，
也不会把 mode/detail 带上，离线排查只能翻审计日志。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from batrader.execution import scheduler
from batrader.logging_setup import AuditLog


def _cfg(tmp_path):
    return SimpleNamespace(
        strategy=SimpleNamespace(interval="4h", universe=["BTCUSDT", "ETHUSDT"]),
        data=SimpleNamespace(state_dir=tmp_path / "state"),
        execution=SimpleNamespace(mode="live", live_freshness_retry_seconds=0,
                                  live_freshness_retries=0),
    )


def _read_beat(tmp_path):
    return json.loads((tmp_path / "state" / "heartbeat.json").read_text(encoding="utf-8"))


def test_heartbeat_carries_mode_detail_and_symbol_bars(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(scheduler.hooks, "alert", lambda *a, **k: None)

    class Res:
        reason = "symbol_not_ready:ETHUSDT"

        def to_dict(self):
            return {"reason": self.reason}

    class Engine:
        def __init__(self):
            self.cfg = cfg
            self.symbol_last = {
                "BTCUSDT": "2024-01-02 00:00:00",
                "ETHUSDT": "2024-01-01 20:00:00",
            }

        def step(self):
            return Res()

    scheduler.run_loop(Engine(), AuditLog(tmp_path / "logs"),
                       poll_seconds=300, max_iterations=1)

    beat = _read_beat(tmp_path)
    assert beat["status"] == "error"
    assert beat["mode"] == "live"
    assert beat["detail"] == "symbol_not_ready:ETHUSDT"
    assert beat["symbols"] == {
        "BTCUSDT": "2024-01-02 00:00:00",
        "ETHUSDT": "2024-01-01 20:00:00",
    }


def test_heartbeat_clears_symbols_when_tick_raises(tmp_path, monkeypatch):
    """上一轮的末根不能挂在异常轮上，否则看板会把旧数据当成仍然新鲜。"""
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(scheduler.hooks, "alert", lambda *a, **k: None)

    class Engine:
        def __init__(self):
            self.cfg = cfg
            self.symbol_last = {}

        def step(self):
            self.symbol_last = {}  # 引擎在 step 开头清空
            raise RuntimeError("boom")

    scheduler.run_loop(Engine(), AuditLog(tmp_path / "logs"),
                       poll_seconds=300, max_iterations=1)

    beat = _read_beat(tmp_path)
    assert beat["status"] == "exception"
    assert beat["symbols"] == {}
    assert "boom" in beat["detail"]
