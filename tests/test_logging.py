from __future__ import annotations

import json

from batrader.logging_setup import AuditLog, new_run_id, setup_app_logger, tail_audit


def test_audit_writes_jsonl(tmp_path):
    log = AuditLog(tmp_path, run_id="r1")
    log.event("fetch", "start", symbol="BTCUSDT", n=1)
    log.error("fetch", "boom", symbol="ETHUSDT")

    files = list(tmp_path.glob("audit-*.jsonl"))
    assert len(files) == 1
    rows = [json.loads(x) for x in files[0].read_text(encoding="utf-8").splitlines()]
    assert rows[0]["run_id"] == "r1"
    assert rows[0]["stage"] == "fetch"
    assert rows[0]["seq"] == 1
    assert rows[1]["event"] == "error"
    assert rows[1]["message"] == "boom"


def test_tail_audit_flattens_files(tmp_path):
    log = AuditLog(tmp_path, run_id="r2")
    for i in range(5):
        log.event("validate", "result", i=i)
    tail = tail_audit(tmp_path, limit=3)
    assert [r["i"] for r in tail] == [2, 3, 4]


def test_run_id_unique():
    assert new_run_id("x") != new_run_id("x")


def test_setup_logger_idempotent(tmp_path):
    a = setup_app_logger(tmp_path, "INFO", name="t1")
    b = setup_app_logger(tmp_path, "INFO", name="t1")
    assert a is b
    assert (tmp_path / "batrader.log").exists()
