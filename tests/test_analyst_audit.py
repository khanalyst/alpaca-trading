"""The audit log: append-only, hash-chained, tamper-evident."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone

import pytest

from book.analyst.audit import ZERO_HASH, AuditLog, ChainedTable, HeadMoved


def _append(log: AuditLog, *, ts: datetime, status: str = "ok", tokens: int = 100,
            cost: float = 0.01, job: str = "digest") -> int:
    return log.append(ts=ts, job=job, template_id="t", template_version="1", provider="fake",
                      model_requested="m", model_returned="m",
                      request={"system": "s", "user": "u", "params": {"model": "m"}},
                      response_text="hello", response={"id": "x"}, input_tokens=tokens,
                      output_tokens=tokens, cost_usd=cost, latency_ms=12, status=status,
                      error=None, decision={"a": 1}, links={"session_date": "2026-12-10"})


def _raw(log: AuditLog, *statements: str) -> None:
    with closing(sqlite3.connect(log.path)) as db:
        for statement in statements:
            db.execute(statement)
        db.commit()


TS = datetime(2026, 12, 10, 21, 0, tzinfo=timezone.utc)


def test_rows_store_the_full_call_and_chain_verifies(tmp_path):
    log = AuditLog(tmp_path / "audit.sqlite3")
    assert log.head() == (0, ZERO_HASH)
    assert [_append(log, ts=TS), _append(log, ts=TS), _append(log, ts=TS)] == [1, 2, 3]
    rows = log.rows()
    assert rows[0]["prev_hash"] == ZERO_HASH
    assert rows[1]["prev_hash"] == rows[0]["row_hash"]
    assert '"user":"u"' in rows[0]["request_json"] and rows[0]["response_text"] == "hello"
    assert rows[0]["ts"] == "2026-12-10T21:00:00.000000+00:00"
    assert log.verify_chain() == (True, None)
    assert log.head() == (3, rows[2]["row_hash"])
    assert [row["seq"] for row in log.rows(seq=2)] == [2]


def test_reopening_continues_the_chain(tmp_path):
    path = tmp_path / "audit.sqlite3"
    _append(AuditLog(path), ts=TS)
    again = AuditLog(path)
    assert _append(again, ts=TS) == 2
    assert again.verify_chain() == (True, None)


@pytest.mark.parametrize("statement", [
    "UPDATE llm_calls SET response_text = 'edited' WHERE seq = 1",
    "DELETE FROM llm_calls WHERE seq = 1",
])
def test_update_and_delete_are_rejected(tmp_path, statement):
    log = AuditLog(tmp_path / "audit.sqlite3")
    _append(log, ts=TS)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        _raw(log, statement)
    assert log.verify_chain() == (True, None)


def test_insert_or_replace_cannot_overwrite_a_row(tmp_path):
    """REPLACE deletes the old row without firing the DELETE trigger, so the
    INSERT trigger has to refuse anything that is not the next link."""
    log = AuditLog(tmp_path / "audit.sqlite3")
    for _ in range(3):
        _append(log, ts=TS)
    row = {**log.rows(seq=2)[0], "response_text": "REWRITTEN"}
    head_hash = log.head()[1]
    statement = f"INTO llm_calls ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})"
    for verb, seq, prev_hash in [("INSERT OR REPLACE", 2, row["prev_hash"]),
                                 ("INSERT OR REPLACE", 2, head_hash),     # right link, taken seq
                                 ("INSERT", 9, head_hash),                # right link, a gap
                                 ("INSERT", 4, row["prev_hash"])]:        # next seq, wrong link
        with closing(sqlite3.connect(log.path)) as db:
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                db.execute(f"{verb} {statement}", list({**row, "seq": seq, "prev_hash": prev_hash}.values()))
    assert log.rows(seq=2)[0]["response_text"] == "hello" and len(log.rows()) == 3
    assert log.verify_chain() == (True, None)


DROP = ("DROP TRIGGER llm_calls_no_update", "DROP TRIGGER llm_calls_no_delete")


@pytest.mark.parametrize("tamper, first_bad", [
    ("UPDATE llm_calls SET response_text = 'edited' WHERE seq = 2", 2),
    ("UPDATE llm_calls SET cost_usd = 0 WHERE seq = 1", 1),
    ("UPDATE llm_calls SET decision_json = '{\"a\":2}' WHERE seq = 3", 3),
    ("DELETE FROM llm_calls WHERE seq = 2", 3),
    ("DELETE FROM llm_calls WHERE seq = 1", 2),
])
def test_tampering_with_triggers_dropped_breaks_the_chain(tmp_path, tamper, first_bad):
    log = AuditLog(tmp_path / "audit.sqlite3")
    for _ in range(4):
        _append(log, ts=TS)
    _raw(log, *DROP, tamper)
    assert log.verify_chain() == (False, first_bad)


def test_rewriting_a_row_with_a_fresh_hash_is_caught_at_the_next_row(tmp_path):
    log = AuditLog(tmp_path / "audit.sqlite3")
    for _ in range(3):
        _append(log, ts=TS)
    row = log.rows(seq=2)[0]
    data = {key: value for key, value in row.items() if key not in ("prev_hash", "row_hash")}
    data["response_text"] = "edited"
    forged = ChainedTable._hash(row["prev_hash"], data)
    _raw(log, *DROP, "UPDATE llm_calls SET response_text = 'edited', "
                     f"row_hash = '{forged}' WHERE seq = 2")
    assert log.verify_chain() == (False, 3)


@pytest.mark.parametrize("tamper, first_bad", [
    ("DELETE FROM llm_calls WHERE seq = 4", 4),         # the newest row removed
    ("DELETE FROM llm_calls WHERE seq >= 2", 2),
    ("DELETE FROM llm_calls", 1),                       # an emptied table is not an intact log
])
def test_a_truncated_tail_fails_verification(tmp_path, tamper, first_bad):
    log = AuditLog(tmp_path / "audit.sqlite3")
    for _ in range(4):
        _append(log, ts=TS)
    _raw(log, *DROP, tamper)
    assert log.verify_chain() == (False, first_bad)
    assert AuditLog(log.path).verify_chain() == (False, first_bad)      # also for a fresh process


def test_a_fully_rechained_history_differs_from_the_anchor(tmp_path):
    log = AuditLog(tmp_path / "audit.sqlite3")
    for _ in range(3):
        _append(log, ts=TS)
    prev_hash, updates = ZERO_HASH, []
    for row in log.rows():
        data = {key: value for key, value in row.items() if key not in ("prev_hash", "row_hash")}
        data["response_text"] = "rewritten"
        forged = ChainedTable._hash(prev_hash, data)
        updates.append(f"UPDATE llm_calls SET response_text = 'rewritten', prev_hash = '{prev_hash}', "
                       f"row_hash = '{forged}' WHERE seq = {row['seq']}")
        prev_hash = forged
    _raw(log, *DROP, *updates)
    assert log.verify_chain() == (False, 3)             # consistent hashes, wrong head
    log._table.anchor_path.write_text("not json")
    with pytest.raises(ValueError, match="unreadable"):
        log.verify_chain()


def test_append_can_require_the_head_the_caller_read(tmp_path):
    table = ChainedTable(tmp_path / "t.sqlite3", "events", {"a": "TEXT"})
    assert table.anchor() is None
    head = table.head()
    assert table.append({"a": "x"}, head) == 1
    with pytest.raises(HeadMoved):
        table.append({"a": "y"}, head)                  # stale: someone appended in between
    assert table.append({"a": "y"}, table.head()) == 2
    assert table.anchor() == table.head() and table.verify_chain() == (True, None)


def test_usage_is_per_new_york_day(tmp_path):
    log = AuditLog(tmp_path / "audit.sqlite3")
    _append(log, ts=datetime(2026, 12, 10, 4, 59, tzinfo=timezone.utc))    # 23:59 on the 9th in NY
    _append(log, ts=datetime(2026, 12, 10, 5, 0, tzinfo=timezone.utc), tokens=10, cost=0.5)
    _append(log, ts=datetime(2026, 12, 11, 4, 0, tzinfo=timezone.utc), tokens=5, cost=0.25,
            status="invalid_output")
    assert log.usage(date(2026, 12, 9)) == (200, 0.01)
    assert log.usage(date(2026, 12, 10)) == (30, 0.75)
    assert log.usage(date(2026, 12, 11)) == (0, 0.0)
    assert len(log.rows(day=date(2026, 12, 10), job="digest")) == 2


def test_bad_status_and_naive_time_are_refused(tmp_path):
    log = AuditLog(tmp_path / "audit.sqlite3")
    with pytest.raises(ValueError):
        _append(log, ts=TS, status="fine")
    with pytest.raises(ValueError):
        _append(log, ts=datetime(2026, 12, 10, 21, 0))
    assert log.rows() == []


def test_chained_table_requires_every_column(tmp_path):
    table = ChainedTable(tmp_path / "t.sqlite3", "events", {"a": "TEXT", "b": "INTEGER"})
    with pytest.raises(ValueError):
        table.append({"a": "x"})
    assert table.append({"a": "x", "b": 1}) == 1
    assert table.verify_chain() == (True, None)
