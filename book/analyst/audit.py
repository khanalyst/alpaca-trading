"""Append-only, hash-chained SQLite tables and the LLM call log built on them.

Why: the previous system kept only hashes of its model calls, so nothing could
be replayed or checked.  Here every call attempt is stored in full, and each
row carries ``row_hash = sha256(prev_hash + canonical_json(all other columns))``
so an edited, removed or reordered row breaks the chain from that row on.
SQLite triggers reject UPDATE, DELETE and any INSERT that is not the next link
(which also stops ``INSERT OR REPLACE`` from overwriting a row); the chain
catches anyone who drops the triggers.  A truncated tail cannot be seen from
the table alone, so the newest ``(seq, row_hash)`` is also kept in a small
anchor file beside the database and checked by ``verify_chain``, and the daily
digest quotes ``head()`` as a second anchor outside the analyst directory.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from ..models import NEW_YORK, UTC
from ..store import atomic_write_json

ZERO_HASH = "0" * 64
STATUSES = ("ok", "error", "timeout", "refused_budget", "invalid_output")


def storable(text: str) -> str:
    """Text SQLite can always store: a lone surrogate (possible in model
    output) becomes a visible backslash escape instead of an encoding error."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def canonical_json(value: Any) -> str:
    """One stable text form per value: sorted keys, no spaces, no NaN."""
    return storable(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                               allow_nan=False))


class HeadMoved(RuntimeError):
    """Another writer appended to the table after the caller read it."""


def removed_log(path: Path | str) -> bool:
    """True when a chained database is gone while an anchor file beside it
    remains: the log was removed, which is not the same as never created."""
    path = Path(path)
    return not path.exists() and any(path.parent.glob(f"{path.name}.*.head"))


def utc_iso(moment: datetime) -> str:
    """Fixed-width UTC timestamp, so text order equals time order."""
    if moment.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


class ChainedTable:
    """One append-only table with a hash chain.

    ``columns`` maps each data column to its SQLite type.  The table also has
    ``seq INTEGER PRIMARY KEY`` (1, 2, 3, ...), ``prev_hash`` and ``row_hash``.
    ``anchor_path`` holds the newest ``(seq, row_hash)``.  It is written just
    before each commit, so it can be one uncommitted row ahead only after a
    crash in that instant, and the next append corrects it.
    """

    def __init__(self, path: Path | str, table: str, columns: Mapping[str, str],
                 index_on: str | None = None) -> None:
        self.path = Path(path)
        self.table = table
        self.columns = tuple(columns)
        self.anchor_path = self.path.with_name(f"{self.path.name}.{table}.head")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = ", ".join(f"{name} {kind}" for name, kind in columns.items())
        with closing(self._connect()) as db:
            db.execute(f"CREATE TABLE IF NOT EXISTS {table} (seq INTEGER PRIMARY KEY, {body}, "
                       "prev_hash TEXT NOT NULL, row_hash TEXT NOT NULL)")
            for verb in ("UPDATE", "DELETE"):
                db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_{verb.lower()} "
                           f"BEFORE {verb} ON {table} BEGIN "
                           f"SELECT RAISE(ABORT, '{table} is append-only'); END")
            # BEFORE INSERT fires ahead of conflict handling, so REPLACE cannot overwrite a row.
            db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_next_link_only BEFORE INSERT ON {table} "
                       f"WHEN NEW.seq IS NOT (SELECT COALESCE(MAX(seq), 0) + 1 FROM {table}) "
                       f"OR NEW.prev_hash IS NOT COALESCE((SELECT row_hash FROM {table} "
                       f"ORDER BY seq DESC LIMIT 1), '{ZERO_HASH}') "
                       f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END")
            if index_on:
                db.execute(f"CREATE INDEX IF NOT EXISTS {table}_{index_on} ON {table} ({index_on})")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    def head(self) -> tuple[int, str]:
        """``(seq, row_hash)`` of the last row; ``(0, ZERO_HASH)`` when empty."""
        with closing(self._connect()) as db:
            return self._head(db)

    def _head(self, db: sqlite3.Connection) -> tuple[int, str]:
        row = db.execute(f"SELECT seq, row_hash FROM {self.table} ORDER BY seq DESC LIMIT 1").fetchone()
        return (row["seq"], row["row_hash"]) if row else (0, ZERO_HASH)

    def anchor(self) -> tuple[int, str] | None:
        """The ``(seq, row_hash)`` high-water mark kept beside the database,
        or None before the first append."""
        try:
            mark = json.loads(self.anchor_path.read_text(encoding="utf-8"))
            return int(mark["seq"]), str(mark["row_hash"])
        except FileNotFoundError:
            return None
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{self.anchor_path.name} is unreadable") from exc

    def append(self, values: Mapping[str, Any],
               expected_head: tuple[int, str] | None = None) -> int:
        """Append one row and return its ``seq``.  Unknown or missing columns
        are an error: a partly filled audit row is worse than a loud failure.
        With ``expected_head`` the row is added only if the table still ends
        where the caller read it; otherwise ``HeadMoved`` is raised."""
        if set(values) != set(self.columns):
            raise ValueError(f"{self.table}: expected columns {sorted(self.columns)}")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")       # serialise writers so seq and prev_hash agree
            try:
                last_seq, prev_hash = self._head(db)
                if expected_head is not None and expected_head != (last_seq, prev_hash):
                    raise HeadMoved(f"{self.table} changed after it was read")
                seq = last_seq + 1
                row_hash = self._hash(prev_hash, {"seq": seq, **values})
                names = ("seq", *self.columns, "prev_hash", "row_hash")
                marks = ", ".join("?" for _ in names)
                db.execute(f"INSERT INTO {self.table} ({', '.join(names)}) VALUES ({marks})",
                           (seq, *(values[name] for name in self.columns), prev_hash, row_hash))
                atomic_write_json(self.anchor_path, {"seq": seq, "row_hash": row_hash})
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return seq

    @staticmethod
    def _hash(prev_hash: str, data: Mapping[str, Any]) -> str:
        return hashlib.sha256((prev_hash + canonical_json(dict(data))).encode("utf-8")).hexdigest()

    def rows(self, where: str = "", params: Sequence[Any] = (),
             columns: str = "*") -> list[dict[str, Any]]:
        """Rows in ``seq`` order, optionally filtered by a SQL condition."""
        sql = f"SELECT {columns} FROM {self.table} {'WHERE ' + where if where else ''} ORDER BY seq"
        with closing(self._connect()) as db:
            return [dict(row) for row in db.execute(sql, tuple(params))]

    def verify_chain(self) -> tuple[bool, int | None]:
        """Recompute every hash and compare the table with its anchor.
        Returns ``(True, None)`` or ``(False, seq)`` for the first row that is
        edited, out of sequence, follows a gap, differs from the anchored hash
        or is missing from the tail."""
        expected_seq, prev_hash = 1, ZERO_HASH
        anchor_seq, anchor_hash = self.anchor() or (0, ZERO_HASH)
        with closing(self._connect()) as db:      # streamed: the log holds full requests
            for row in db.execute(f"SELECT * FROM {self.table} ORDER BY seq"):
                data = {name: row[name] for name in ("seq", *self.columns)}
                if (row["seq"] != expected_seq or row["prev_hash"] != prev_hash
                        or row["row_hash"] != self._hash(prev_hash, data)
                        or (row["seq"] == anchor_seq and row["row_hash"] != anchor_hash)):
                    return False, row["seq"]
                expected_seq, prev_hash = expected_seq + 1, row["row_hash"]
        if anchor_seq >= expected_seq:
            return False, expected_seq            # rows up to the anchored one are gone
        return True, None


_LLM_COLUMNS = {
    "ts": "TEXT NOT NULL", "job": "TEXT NOT NULL", "template_id": "TEXT NOT NULL",
    "template_version": "TEXT NOT NULL", "provider": "TEXT NOT NULL",
    "model_requested": "TEXT NOT NULL", "model_returned": "TEXT",
    "request_json": "TEXT NOT NULL", "response_text": "TEXT", "response_json": "TEXT",
    "input_tokens": "INTEGER NOT NULL", "output_tokens": "INTEGER NOT NULL",
    "cost_usd": "REAL NOT NULL", "latency_ms": "INTEGER NOT NULL",
    "status": f"TEXT NOT NULL CHECK (status IN {STATUSES!r})", "error": "TEXT",
    "decision_json": "TEXT", "links_json": "TEXT NOT NULL",
}


class AuditLog:
    """The log of every LLM call attempt, including failures, budget refusals
    and invalid outputs.  Stores the full request and the raw response so a
    call can be replayed and reviewed, never just its hash."""

    def __init__(self, path: Path | str) -> None:
        self._table = ChainedTable(path, "llm_calls", _LLM_COLUMNS, index_on="ts")
        self.path = self._table.path

    def append(self, *, ts: datetime, job: str, template_id: str, template_version: str,
               provider: str, model_requested: str, model_returned: str | None,
               request: Mapping[str, Any], response_text: str | None, response: Any,
               input_tokens: int, output_tokens: int, cost_usd: float, latency_ms: int,
               status: str, error: str | None, decision: Any, links: Mapping[str, Any]) -> int:
        """Record one call attempt and return its ``seq``."""
        if status not in STATUSES:
            raise ValueError(f"unknown audit status {status!r}")
        return self._table.append({
            "ts": utc_iso(ts), "job": job, "template_id": template_id,
            "template_version": template_version, "provider": provider,
            "model_requested": model_requested, "model_returned": model_returned,
            "request_json": canonical_json(request),
            "response_text": None if response_text is None else storable(response_text),
            "response_json": None if response is None else canonical_json(response),
            "input_tokens": int(input_tokens), "output_tokens": int(output_tokens),
            "cost_usd": round(float(cost_usd), 8), "latency_ms": int(latency_ms),
            "status": status, "error": None if error is None else storable(error),
            "decision_json": None if decision is None else canonical_json(decision),
            "links_json": canonical_json(dict(links)),
        })

    def verify_chain(self) -> tuple[bool, int | None]:
        return self._table.verify_chain()

    def head(self) -> tuple[int, str]:
        return self._table.head()

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Hold the log for one caller, across threads and processes, so that
        a budget check and the row it leads to cannot interleave with another
        caller's.  The lock is a file beside the database."""
        with open(self.path.with_name(f"{self.path.name}.lock"), "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)    # released when the file is closed
            yield

    def usage(self, day: date) -> tuple[int, float]:
        """Tokens and cost of all calls made on a New York calendar day (the
        budget day, so one trading session is charged to one budget)."""
        where, params = _day_filter(day)
        tokens, cost = 0, 0.0
        for row in self._table.rows(where, params, "input_tokens, output_tokens, cost_usd"):
            tokens += row["input_tokens"] + row["output_tokens"]
            cost += row["cost_usd"]
        return tokens, cost

    def rows(self, *, job: str | None = None, day: date | None = None,
             seq: int | None = None) -> list[dict[str, Any]]:
        """Audit rows in order, optionally for one job, budget day or seq."""
        clauses: list[str] = []
        params: list[Any] = []
        if job is not None:
            clauses.append("job = ?")
            params.append(job)
        if seq is not None:
            clauses.append("seq = ?")
            params.append(seq)
        if day is not None:
            where, day_params = _day_filter(day)
            clauses.append(where)
            params.extend(day_params)
        return self._table.rows(" AND ".join(clauses), params)


def _day_filter(day: date) -> tuple[str, list[str]]:
    start = datetime.combine(day, time.min, tzinfo=NEW_YORK)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=NEW_YORK)
    return "ts >= ? AND ts < ?", [utc_iso(start), utc_iso(end)]
