from __future__ import annotations

import json
from pathlib import Path

import pytest

from batrader.execution import state as state_mod
from batrader.execution.state import (
    PaperState,
    StateCorrupt,
    append_journal,
    load_state,
    save_state,
)


def test_state_roundtrip(tmp_path):
    st = PaperState(cash=123.4, capital=1000.0, last_bar="2024-01-01 00:00:00", last_target=["A"])
    st.positions = {"A": 1.5}
    st.trades = 3
    save_state(tmp_path / "s.json", st)
    back = load_state(tmp_path / "s.json")
    assert back.cash == 123.4
    assert back.positions == {"A": 1.5}
    assert back.last_bar == "2024-01-01 00:00:00"
    assert back.last_target == ["A"]
    assert back.trades == 3


def test_equity_and_weights():
    st = PaperState(cash=100.0, capital=100.0)
    st.positions = {"A": 1.0, "B": 2.0}
    prices = {"A": 100.0, "B": 50.0}
    assert st.equity(prices) == 300.0
    w = st.weights(prices)
    assert w["A"] == 100 / 300
    assert w["B"] == 100 / 300


def test_prune_dust():
    st = PaperState(cash=0.0)
    st.positions = {"A": 0.000001, "B": 1.0}
    st.prune_dust({"A": 100.0, "B": 100.0}, min_notional=0.01)
    assert "A" not in st.positions
    assert "B" in st.positions


def test_missing_state(tmp_path):
    assert load_state(tmp_path / "nope.json") is None


def test_journal_append(tmp_path):
    p = tmp_path / "j.jsonl"
    append_journal(p, {"a": 1})
    append_journal(p, {"a": 2})
    rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
    assert [r["a"] for r in rows] == [1, 2]


def test_apply_fill_tracks_weighted_avg_cost():
    st = PaperState(cash=0.0)
    st.apply_fill("A", "buy", 1.0, 100.0)
    st.apply_fill("A", "buy", 1.0, 200.0)
    assert st.positions["A"] == 2.0
    assert st.avg_cost["A"] == 150.0

    st.apply_fill("A", "sell", 0.5, 300.0)
    assert st.positions["A"] == 1.5
    assert st.avg_cost["A"] == 150.0, "部分卖出不改变成本价"

    st.apply_fill("A", "sell", 1.5, 400.0)
    assert "A" not in st.positions
    assert "A" not in st.avg_cost, "清仓后不应残留成本价"


def test_avg_cost_roundtrip_and_legacy_state(tmp_path):
    st = PaperState(cash=0.0)
    st.apply_fill("A", "buy", 2.0, 50.0)
    save_state(tmp_path / "s.json", st)
    assert load_state(tmp_path / "s.json").avg_cost == {"A": 50.0}

    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"version": 2, "cash": 1.0, "positions": {"A": 1.0}}), encoding="utf-8")
    back = load_state(legacy)
    assert back.positions == {"A": 1.0}
    assert back.avg_cost == {}, "旧版状态没有成本价应容忍为空"


# ---------- 落盘加固：pm2 反复重启 / 断电都不能留下读不出的账户 ----------


def test_save_state_fsyncs_before_publishing(tmp_path, monkeypatch):
    """先 fsync 临时文件再 replace：否则掉电后 rename 落了盘、内容还在 page cache，读出来是空文件。"""
    events = []
    real_replace, real_fsync = state_mod.os.replace, state_mod.os.fsync

    def spy_replace(src, dst):
        events.append(("replace", Path(src).name, Path(dst).name))
        return real_replace(src, dst)

    def spy_fsync(fd):
        events.append(("fsync", fd))
        return real_fsync(fd)

    monkeypatch.setattr(state_mod.os, "replace", spy_replace)
    monkeypatch.setattr(state_mod.os, "fsync", spy_fsync)
    save_state(tmp_path / "s.json", PaperState(cash=1.0))

    kinds = [e[0] for e in events]
    assert "fsync" in kinds and "replace" in kinds
    assert kinds.index("fsync") < kinds.index("replace"), "内容没落盘就 rename 等于没做原子写"


def test_save_state_never_reuses_one_temp_name(tmp_path, monkeypatch):
    """固定名 s.json.tmp 会让两个写者互相踩：A 写完 rename，B 又往同名文件里写半截。"""
    seen = []
    real_replace = state_mod.os.replace

    def spy(src, dst):
        seen.append(Path(src).name)
        return real_replace(src, dst)

    monkeypatch.setattr(state_mod.os, "replace", spy)
    st = PaperState(cash=1.0)
    save_state(tmp_path / "s.json", st)
    save_state(tmp_path / "s.json", st)

    assert len(set(seen)) == len(seen), seen
    assert all(name != "s.json.tmp" for name in seen)


def test_save_state_leaves_no_temp_trash(tmp_path):
    save_state(tmp_path / "s.json", PaperState(cash=1.0))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["s.json", "s.json.bak"]


def test_a_crash_during_publish_keeps_the_old_state(tmp_path, monkeypatch):
    path = tmp_path / "s.json"
    save_state(path, PaperState(cash=111.0, last_bar="old"))

    def boom(_src, _dst):
        raise OSError("device busy")

    monkeypatch.setattr(state_mod.os, "replace", boom)
    with pytest.raises(OSError):
        save_state(path, PaperState(cash=222.0, last_bar="new"))

    monkeypatch.undo()
    assert load_state(path).last_bar == "old"
    assert list(tmp_path.glob("*.tmp")) == [], "失败的写入不能留下垃圾临时文件"


def test_backup_keeps_the_last_good_copy(tmp_path):
    path = tmp_path / "s.json"
    save_state(path, PaperState(cash=1.0, last_bar="第一版"))
    save_state(path, PaperState(cash=2.0, last_bar="第二版"))
    assert json.loads(path.with_name("s.json.bak").read_text(encoding="utf-8"))["last_bar"] == "第二版"


def test_corrupt_state_recovers_from_the_backup(tmp_path):
    path = tmp_path / "s.json"
    save_state(path, PaperState(cash=1.0, positions={"A": 2.0}, last_bar="好的"))
    path.write_text('{"cash": 9.9, "posi', encoding="utf-8")  # 半截 JSON

    notes = []
    back = load_state(path, on_recover=notes.append)
    assert back.last_bar == "好的"
    assert back.positions == {"A": 2.0}
    assert len(notes) == 1
    assert "s.json" in notes[0] and "bak" in notes[0], "恢复必须留下能定位到文件的说明"


def test_an_empty_state_file_counts_as_corrupt(tmp_path):
    path = tmp_path / "s.json"
    save_state(path, PaperState(cash=1.0, last_bar="好的"))
    path.write_text("", encoding="utf-8")
    assert load_state(path, on_recover=lambda _m: None).last_bar == "好的"


def test_unreadable_state_raises_instead_of_blindly_starting_fresh(tmp_path):
    """主文件坏 + 备份也坏时不能返回 None：那会被读成「没有账户」，实盘会照余额重建仓位。"""
    path = tmp_path / "s.json"
    save_state(path, PaperState(cash=1.0))
    path.write_text("{坏", encoding="utf-8")
    path.with_name("s.json.bak").write_text("{也坏", encoding="utf-8")

    with pytest.raises(StateCorrupt) as exc:
        load_state(path)
    assert "s.json" in str(exc.value)


def test_missing_state_is_still_none(tmp_path):
    assert load_state(tmp_path / "gone.json", on_recover=lambda _m: pytest.fail("不该触发恢复")) is None
