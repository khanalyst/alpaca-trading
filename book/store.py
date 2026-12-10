"""The trader's journal: one SQLite database plus the heartbeat file.

Everything the runner must remember across restarts lives here: runs,
decisions, order intents (written before submission), lots, equity marks,
events and small pieces of state.  The database runs in WAL mode so a reader
(the report, the CLI) never blocks the trader.  Every write is a transaction;
``Store.transaction()`` groups several calls into one atomic step.

Conventions: dictionaries returned by the query methods are JSON-ready (dates
as "YYYY-MM-DD", timestamps as UTC ISO strings); lots come back as
``book.models.Lot``.  One ``Store`` belongs to one thread.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from .models import (OPEN_ORDER_STATUSES, UTC, AccountSnapshot, Action, BrokerOrder, Decision,
                     Exposure, Lot, OrderRequest, Quote, Side, to_jsonable)

SCHEMA_VERSION = 1
LEVELS = ("info", "warning", "critical")
INTENT_STATUS = "intent"       # journalled, outcome of the submission not yet known

_SCHEMA = """
CREATE TABLE schema_version (version INTEGER NOT NULL);
CREATE TABLE runs (
    run_id TEXT PRIMARY KEY, kind TEXT NOT NULL, session_date TEXT NOT NULL,
    status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
    config_fingerprint TEXT NOT NULL, code_version TEXT NOT NULL,
    started_at TEXT NOT NULL, finished_at TEXT, UNIQUE (kind, session_date));
CREATE TABLE decisions (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id),
    session_date TEXT NOT NULL, decision_id TEXT NOT NULL, sleeve TEXT NOT NULL,
    symbol TEXT NOT NULL, action TEXT NOT NULL, side TEXT NOT NULL, qty INTEGER NOT NULL,
    ref_price REAL, reason TEXT NOT NULL, detail TEXT NOT NULL, strength REAL,
    lot_id TEXT, signal TEXT NOT NULL, client_order_id TEXT, bid REAL, ask REAL,
    spread_bps REAL);
CREATE INDEX decisions_by_session ON decisions(session_date);
CREATE TABLE orders (
    client_order_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id),
    session_date TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL, qty INTEGER NOT NULL,
    type TEXT NOT NULL, time_in_force TEXT NOT NULL, limit_price REAL, ref_price REAL,
    bid REAL, ask REAL, parts TEXT NOT NULL, status TEXT NOT NULL,
    broker_order_id TEXT NOT NULL DEFAULT '', filled_qty INTEGER NOT NULL DEFAULT 0,
    filled_avg_price REAL, submitted_at TEXT, filled_at TEXT,
    reject_reason TEXT NOT NULL DEFAULT '', official_close REAL, settled_at TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX orders_by_session ON orders(session_date);
CREATE TABLE lots (
    lot_id TEXT PRIMARY KEY, sleeve TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
    qty INTEGER NOT NULL CHECK (qty > 0), entry_date TEXT NOT NULL, entry_price REAL NOT NULL,
    benchmark_entry_price REAL, exit_date TEXT, exit_price REAL, benchmark_exit_price REAL,
    exit_reason TEXT NOT NULL DEFAULT '', entry_order_id TEXT, exit_order_id TEXT);
CREATE TABLE equity (
    id INTEGER PRIMARY KEY, ts TEXT NOT NULL, session_date TEXT NOT NULL, kind TEXT NOT NULL,
    equity REAL NOT NULL, cash REAL NOT NULL, buying_power REAL NOT NULL,
    last_equity REAL NOT NULL, long REAL NOT NULL, short REAL NOT NULL);
CREATE UNIQUE INDEX equity_close_per_session ON equity(session_date) WHERE kind = 'close';
CREATE TABLE events (
    id INTEGER PRIMARY KEY, ts TEXT NOT NULL, level TEXT NOT NULL, kind TEXT NOT NULL,
    message TEXT NOT NULL, detail TEXT);
CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)
"""

_ORDER_COLUMNS = ("client_order_id, run_id, session_date, symbol, side, qty, type, time_in_force, "
                  "limit_price, ref_price, bid, ask, status, broker_order_id, filled_qty, "
                  "filled_avg_price, submitted_at, filled_at, reject_reason, official_close, "
                  "settled_at, created_at, updated_at")
_LOT_COLUMNS = ("lot_id, sleeve, symbol, side, qty, entry_date, entry_price, "
                "benchmark_entry_price, exit_date, exit_price, benchmark_exit_price, exit_reason")


class StoreError(RuntimeError):
    """The journal cannot be opened or a write would break its invariants."""


def _plain(value: Any) -> Any:
    """JSON fallback: numpy scalars become Python numbers, the rest text."""
    return value.item() if hasattr(value, "item") else str(value)


def _json(value: Any) -> str:
    return json.dumps(to_jsonable(value), sort_keys=True, default=_plain)


def atomic_write_json(path: Path | str, payload: Any) -> None:
    """Write JSON so a reader sees the old file or the new one, never a torn
    one: temp file in the same directory, fsync, rename, fsync the directory."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(to_jsonable(payload), indent=1, sort_keys=True, allow_nan=False,
                      default=_plain)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temp.open("w", encoding="utf-8") as handle:
            handle.write(text + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    try:
        fd = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return                      # directory fsync is unavailable on some platforms
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_heartbeat(path: Path | str) -> dict | None:
    """Return the heartbeat payload, or None when it is missing or unreadable."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _iso(ts: datetime) -> str:
    if ts.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return ts.astimezone(UTC).isoformat()


def _num(value: float | None) -> float | None:
    """SQLite turns NaN into NULL silently; do it explicitly."""
    return None if value is None or value != value else float(value)


def _decision_from_json(raw: Mapping[str, Any]) -> Decision:
    ref = raw.get("ref_price")
    return Decision(sleeve=raw["sleeve"], symbol=raw["symbol"], action=Action(raw["action"]),
                    side=Side(raw["side"]), qty=int(raw["qty"]),
                    ref_price=float("nan") if ref is None else float(ref),
                    reason=raw["reason"], detail=raw.get("detail", ""),
                    strength=float(raw.get("strength") or 0.0), lot_id=raw.get("lot_id"),
                    signal=dict(raw.get("signal") or {}))


def _lot(row: sqlite3.Row) -> Lot:
    return Lot(lot_id=row["lot_id"], sleeve=row["sleeve"], symbol=row["symbol"],
               side=Side(row["side"]), qty=row["qty"],
               entry_date=date.fromisoformat(row["entry_date"]), entry_price=row["entry_price"],
               benchmark_entry_price=row["benchmark_entry_price"],
               exit_date=date.fromisoformat(row["exit_date"]) if row["exit_date"] else None,
               exit_price=row["exit_price"], benchmark_exit_price=row["benchmark_exit_price"],
               exit_reason=row["exit_reason"])


class Store:
    """Journal for one runtime directory.  ``clock`` supplies the bookkeeping
    timestamps (run start, order update), so the simulator can drive time."""

    def __init__(self, runtime_dir: Path | str, *,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.runtime_dir = Path(runtime_dir)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.runtime_dir / "journal.sqlite3"
        self.heartbeat_path = self.runtime_dir / "heartbeat.json"
        self._clock = clock or (lambda: datetime.now(UTC))
        self._depth = 0
        self._db = sqlite3.connect(self.db_path, isolation_level=None, timeout=10.0)
        self._db.row_factory = sqlite3.Row
        for pragma in ("journal_mode=WAL", "synchronous=FULL", "foreign_keys=ON",
                       "busy_timeout=10000"):
            self._db.execute(f"PRAGMA {pragma}")
        try:
            self._open_schema()
        except BaseException:
            self._db.close()
            raise

    def _open_schema(self) -> None:
        """Create the schema in an empty database; otherwise check its version
        with a plain read, so opening never waits for the trader's write lock."""
        if not self._tables():
            with self.transaction():
                if not self._tables():          # another process may have just created it
                    for statement in _SCHEMA.split(";"):
                        self._db.execute(statement)
                    self._db.execute("INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,))
        if "schema_version" not in self._tables():
            raise StoreError(f"{self.db_path} is not a book journal")
        row = self._db.execute("SELECT version FROM schema_version").fetchone()
        if row is None or row[0] != SCHEMA_VERSION:
            found = None if row is None else row[0]
            raise StoreError(f"{self.db_path} has schema version {found}; this build only "
                             f"understands version {SCHEMA_VERSION}")

    def _tables(self) -> set[str]:
        return {row[0] for row in self._db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Group writes into one atomic step.  Nested use joins the outer
        transaction; an exception that escapes the outermost block rolls
        everything back."""
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        self._db.execute("BEGIN IMMEDIATE")
        self._depth = 1
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        else:
            self._db.execute("COMMIT")
        finally:
            self._depth = 0

    def _rows(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        return [dict(row) for row in self._db.execute(sql, params)]

    # ---------------------------------------------------------------- runs

    def start_run(self, kind: str, session_date: date, *, config_fingerprint: str,
                  code_version: str) -> dict:
        """Open the run of ``kind`` for the session, or return the one that
        already exists.  The result carries ``resumed`` (True when the row was
        already there) and its ``status``, so a restarted close or reconcile
        run can resume or do nothing.  Every kind has at most one row per
        session; monitor cycles therefore share one row."""
        run_id = f"{kind}-{session_date.isoformat()}"
        with self.transaction():
            created = self._db.execute(
                "INSERT OR IGNORE INTO runs (run_id, kind, session_date, status, "
                "config_fingerprint, code_version, started_at) "
                "VALUES (?, ?, ?, 'running', ?, ?, ?)",
                (run_id, kind, session_date.isoformat(), config_fingerprint, code_version,
                 _iso(self._clock()))).rowcount == 1
        return {**self.get_run(kind, session_date), "resumed": not created}

    def finish_run(self, run_id: str, status: str, detail: str = "") -> None:
        with self.transaction():
            done = self._db.execute(
                "UPDATE runs SET status = ?, detail = ?, finished_at = ? WHERE run_id = ?",
                (status, detail, _iso(self._clock()), run_id)).rowcount
        if not done:
            raise KeyError(f"unknown run {run_id}")

    def get_run(self, kind: str, session_date: date) -> dict | None:
        rows = self._rows("SELECT * FROM runs WHERE kind = ? AND session_date = ?",
                          (kind, session_date.isoformat()))
        return rows[0] if rows else None

    def list_runs(self, kind: str | None = None, since: date | None = None) -> list[dict]:
        """Runs in session order; ``since`` is an inclusive session date."""
        return self._rows(
            "SELECT * FROM runs WHERE (?1 IS NULL OR kind = ?1) "
            "AND (?2 IS NULL OR session_date >= ?2) ORDER BY session_date, started_at, run_id",
            (kind, since.isoformat() if since else None))

    # ----------------------------------------------------------- decisions

    def record_decisions(self, run_id: str, session_date: date, decisions: Sequence[Decision],
                         quotes: Mapping[str, Quote] | None = None,
                         order_ids: Mapping[str, str] | None = None) -> None:
        """Journal the decisions of one run, replacing whatever that run
        recorded before (a resumed run rewrites its own rows).  ``quotes`` and
        ``order_ids`` are keyed by symbol; the order id is attached to the
        enter and exit decisions of that symbol."""
        quotes, order_ids = quotes or {}, order_ids or {}
        day = session_date.isoformat()
        with self.transaction():
            self._db.execute("DELETE FROM decisions WHERE run_id = ?", (run_id,))
            for item in decisions:
                quote = quotes.get(item.symbol)
                order_id = order_ids.get(item.symbol) if item.action is not Action.SKIP else None
                self._db.execute(
                    "INSERT INTO decisions (run_id, session_date, decision_id, sleeve, symbol, "
                    "action, side, qty, ref_price, reason, detail, strength, lot_id, signal, "
                    "client_order_id, bid, ask, spread_bps) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (run_id, day, f"{day}/{item.sleeve}/{item.symbol}/{item.action.value}",
                     item.sleeve, item.symbol, item.action.value, item.side.value, int(item.qty),
                     _num(item.ref_price), item.reason, item.detail, _num(item.strength),
                     item.lot_id, _json(item.signal), order_id,
                     _num(quote.bid) if quote else None, _num(quote.ask) if quote else None,
                     _num(quote.spread_bps) if quote else None))

    def decisions(self, session_date: date | None = None,
                  since: date | None = None) -> list[dict]:
        """Decision rows in journal order, each with its stable ``decision_id``
        ("<session_date>/<sleeve>/<symbol>/<action>") and ``signal`` as a dict."""
        rows = self._rows(
            "SELECT decision_id, run_id, session_date, sleeve, symbol, action, side, qty, "
            "ref_price, reason, detail, strength, lot_id, signal, client_order_id, bid, ask, "
            "spread_bps FROM decisions WHERE (?1 IS NULL OR session_date = ?1) "
            "AND (?2 IS NULL OR session_date >= ?2) ORDER BY session_date, id",
            (session_date.isoformat() if session_date else None,
             since.isoformat() if since else None))
        for row in rows:
            row["signal"] = json.loads(row["signal"])
        return rows

    # -------------------------------------------------------------- orders

    def record_order_intent(self, run_id: str, session_date: date, request: OrderRequest, *,
                            ref_price: float, quote: Quote | None = None,
                            parts: Sequence[Decision] = ()) -> None:
        """Write-ahead record of an order, to be called BEFORE submission.  A
        crash between this write and the broker's answer leaves a row in
        status "intent", which the next run resolves by client order id.
        Calling it again for the same id changes nothing."""
        now = _iso(self._clock())
        with self.transaction():
            self._db.execute(
                "INSERT OR IGNORE INTO orders (client_order_id, run_id, session_date, symbol, "
                "side, qty, type, time_in_force, limit_price, ref_price, bid, ask, parts, status, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (request.client_order_id, run_id, session_date.isoformat(), request.symbol,
                 request.side, request.qty, request.type, request.time_in_force,
                 request.limit_price, _num(ref_price), _num(quote.bid) if quote else None,
                 _num(quote.ask) if quote else None,
                 _json(list(parts)), INTENT_STATUS, now, now))

    def update_order(self, order: BrokerOrder, *, official_close: float | None = None) -> None:
        """Copy the broker's view of a journalled order into its row.  A known
        reject reason or official close is kept when the update carries none."""
        with self.transaction():
            done = self._db.execute(
                "UPDATE orders SET status = ?, broker_order_id = ?, filled_qty = ?, "
                "filled_avg_price = ?, submitted_at = COALESCE(?, submitted_at), filled_at = ?, "
                "reject_reason = CASE WHEN ?7 != '' THEN ?7 ELSE reject_reason END, "
                "official_close = COALESCE(?, official_close), updated_at = ? "
                "WHERE client_order_id = ?",
                (order.status, order.broker_order_id, int(order.filled_qty),
                 _num(order.filled_avg_price),
                 _iso(order.submitted_at) if order.submitted_at else None,
                 _iso(order.filled_at) if order.filled_at else None, order.reject_reason,
                 _num(official_close), _iso(self._clock()), order.client_order_id)).rowcount
        if not done:
            raise KeyError(f"order {order.client_order_id} has no journalled intent")

    def mark_order(self, client_order_id: str, status: str, *, reject_reason: str = "") -> None:
        """Set the status of an order the broker holds no record of, for
        example an intent it refused outright."""
        with self.transaction():
            done = self._db.execute(
                "UPDATE orders SET status = ?, reject_reason = ?, updated_at = ? "
                "WHERE client_order_id = ?",
                (status, reject_reason, _iso(self._clock()), client_order_id)).rowcount
        if not done:
            raise KeyError(f"order {client_order_id} has no journalled intent")

    def mark_settled(self, client_order_id: str) -> None:
        """Stamp an order as settled: its fills have been turned into lots.
        Call it inside the same ``transaction()`` as those lot changes, so a
        crash can never leave an order half settled or settled twice."""
        with self.transaction():
            done = self._db.execute(
                "UPDATE orders SET settled_at = COALESCE(settled_at, ?) WHERE client_order_id = ?",
                (_iso(self._clock()), client_order_id)).rowcount
        if not done:
            raise KeyError(f"order {client_order_id} has no journalled intent")

    def orders(self, session_date: date | None = None, open_only: bool = False,
               since: date | None = None) -> list[dict]:
        """Order rows in journal order.  ``open_only`` keeps unresolved
        intents and orders the broker still reports as working.  ``settled_at``
        is null until ``mark_settled``."""
        rows = self._rows(
            f"SELECT {_ORDER_COLUMNS} FROM orders WHERE (?1 IS NULL OR session_date = ?1) "
            "AND (?2 IS NULL OR session_date >= ?2) ORDER BY session_date, created_at, rowid",
            (session_date.isoformat() if session_date else None,
             since.isoformat() if since else None))
        if open_only:
            rows = [row for row in rows
                    if row["status"] == INTENT_STATUS or row["status"] in OPEN_ORDER_STATUSES]
        return rows

    def order_parts(self, client_order_id: str) -> list[Decision]:
        """The decisions an order implements, as journalled with its intent,
        so a restarted reconcile run can still attribute the fill."""
        row = self._db.execute("SELECT parts FROM orders WHERE client_order_id = ?",
                               (client_order_id,)).fetchone()
        if row is None:
            raise KeyError(f"order {client_order_id} has no journalled intent")
        return [_decision_from_json(part) for part in json.loads(row["parts"])]

    # ---------------------------------------------------------------- lots

    @staticmethod
    def new_lot_id(session_date: date, sleeve: str, symbol: str) -> str:
        """Deterministic, so a re-run of the same reconcile step cannot open
        the same lot twice."""
        return f"{session_date:%Y%m%d}-{sleeve}-{symbol}"

    def open_lot(self, lot: Lot, *, order_id: str | None = None) -> None:
        """Journal a new open lot.  Repeating the call for a lot that is
        already journalled is a no-op; an id that belongs to a different
        sleeve, symbol or side is refused."""
        if not lot.is_open or lot.qty <= 0:
            raise ValueError("open_lot needs an open lot with a positive quantity")
        with self.transaction():
            existing = self.get_lot(lot.lot_id)
            if existing is not None:
                if (existing.sleeve, existing.symbol, existing.side) != (lot.sleeve, lot.symbol,
                                                                         lot.side):
                    raise StoreError(f"lot id {lot.lot_id} is already used by another lot")
                return
            self._db.execute(
                "INSERT INTO lots (lot_id, sleeve, symbol, side, qty, entry_date, entry_price, "
                "benchmark_entry_price, entry_order_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (lot.lot_id, lot.sleeve, lot.symbol, lot.side.value, int(lot.qty),
                 lot.entry_date.isoformat(), float(lot.entry_price),
                 _num(lot.benchmark_entry_price),
                 order_id))

    def close_lot(self, lot_id: str, qty: int, *, exit_date: date, exit_price: float,
                  exit_reason: str, benchmark_exit_price: float | None = None,
                  order_id: str | None = None) -> Lot:
        """Close ``qty`` shares of an open lot and return the closed lot.  A
        partial close splits the lot: the closed part becomes its own row
        "<lot_id>.pN" and the remainder stays open under the original id.  Not
        idempotent; wrap a reconcile step in ``transaction()`` so a crash
        cannot leave it half applied."""
        with self.transaction():
            lot = self.get_lot(lot_id)
            if lot is None:
                raise KeyError(f"unknown lot {lot_id}")
            if not lot.is_open:
                raise StoreError(f"lot {lot_id} is already closed")
            if not 0 < qty <= lot.qty:
                raise ValueError(f"cannot close {qty} of {lot.qty} shares in lot {lot_id}")
            qty = int(qty)
            exit_values = (exit_date.isoformat(), float(exit_price),
                           _num(benchmark_exit_price), exit_reason, order_id)
            closed_id = lot_id
            if qty == lot.qty:
                self._db.execute(
                    "UPDATE lots SET exit_date = ?, exit_price = ?, benchmark_exit_price = ?, "
                    "exit_reason = ?, exit_order_id = ? WHERE lot_id = ?", (*exit_values, lot_id))
            else:
                prefix = f"{lot_id}.p"
                parts = self._db.execute(
                    "SELECT COUNT(*) FROM lots WHERE substr(lot_id, 1, ?) = ?",
                    (len(prefix), prefix)).fetchone()[0]
                closed_id = f"{prefix}{parts + 1}"
                self._db.execute(
                    "INSERT INTO lots (lot_id, sleeve, symbol, side, qty, entry_date, "
                    "entry_price, benchmark_entry_price, entry_order_id, exit_date, exit_price, "
                    "benchmark_exit_price, exit_reason, exit_order_id) "
                    "SELECT ?, sleeve, symbol, side, ?, entry_date, entry_price, "
                    "benchmark_entry_price, entry_order_id, ?, ?, ?, ?, ? FROM lots "
                    "WHERE lot_id = ?", (closed_id, qty, *exit_values, lot_id))
                self._db.execute("UPDATE lots SET qty = qty - ? WHERE lot_id = ?", (qty, lot_id))
            return self.get_lot(closed_id)

    def get_lot(self, lot_id: str) -> Lot | None:
        row = self._db.execute(f"SELECT {_LOT_COLUMNS} FROM lots WHERE lot_id = ?",
                               (lot_id,)).fetchone()
        return _lot(row) if row else None

    def open_lots(self, sleeve: str | None = None) -> list[Lot]:
        return [_lot(row) for row in self._db.execute(
            f"SELECT {_LOT_COLUMNS} FROM lots WHERE exit_date IS NULL "
            "AND (?1 IS NULL OR sleeve = ?1) ORDER BY entry_date, lot_id", (sleeve,))]

    def closed_lots(self, since: date | None = None) -> list[Lot]:
        """Closed lots in exit order; ``since`` is an inclusive exit date."""
        return [_lot(row) for row in self._db.execute(
            f"SELECT {_LOT_COLUMNS} FROM lots WHERE exit_date IS NOT NULL "
            "AND (?1 IS NULL OR exit_date >= ?1) ORDER BY exit_date, lot_id",
            (since.isoformat() if since else None,))]

    def net_positions(self) -> dict[str, int]:
        """Signed share count per symbol across all open lots; this is what
        the broker's positions must match."""
        net: dict[str, int] = {}
        for lot in self.open_lots():
            net[lot.symbol] = net.get(lot.symbol, 0) + lot.signed_qty
        return {symbol: qty for symbol, qty in sorted(net.items()) if qty}

    # -------------------------------------------------------------- equity

    def record_equity(self, ts: datetime, session_date: date, kind: str,
                      account: AccountSnapshot, exposure: Exposure) -> None:
        """Store an equity mark.  A "close" mark is unique per session (a
        second one replaces the first); "intraday" marks accumulate.  Exposure
        is undefined (NaN) at non-positive equity; it is then stored as 0 with
        a warning event, because the mark matters most at exactly that moment."""
        if kind not in ("close", "intraday"):
            raise ValueError("equity kind must be 'close' or 'intraday'")
        day = session_date.isoformat()
        sides = [_num(exposure.long), _num(exposure.short)]
        with self.transaction():
            if None in sides:
                self.log_event("warning", "exposure_undefined",
                               f"Exposure is undefined at equity {account.equity}; the {kind} "
                               f"mark of {day} stores it as 0.", ts=ts)
            if kind == "close":
                self._db.execute("DELETE FROM equity WHERE kind = 'close' AND session_date = ?",
                                 (day,))
            self._db.execute(
                "INSERT INTO equity (ts, session_date, kind, equity, cash, buying_power, "
                "last_equity, long, short) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_iso(ts), day, kind, *(float(value) for value in (
                    account.equity, account.cash, account.buying_power, account.last_equity)),
                 *(side or 0.0 for side in sides)))

    def equity_closes(self) -> list[dict]:
        """One row per session with a close mark, oldest first."""
        return self._rows("SELECT session_date, ts, equity, cash, buying_power, last_equity, "
                          "long, short FROM equity WHERE kind = 'close' ORDER BY session_date")

    def peak_equity(self, since: date | None = None) -> float | None:
        """Highest closing equity on record, optionally from ``since``
        (inclusive) onwards.  Intraday marks do not count."""
        return self._db.execute(
            "SELECT MAX(equity) FROM equity WHERE kind = 'close' "
            "AND (?1 IS NULL OR session_date >= ?1)",
            (since.isoformat() if since else None,)).fetchone()[0]

    # -------------------------------------------------------------- events

    def log_event(self, level: str, kind: str, message: str, detail: Any = None,
                  ts: datetime | None = None) -> None:
        """Append an operator-facing event.  An unknown level is stored as
        "warning": logging must not be what stops a run."""
        level = level if level in LEVELS else "warning"
        encoded = None if detail is None else _json(detail)
        with self.transaction():
            self._db.execute(
                "INSERT INTO events (ts, level, kind, message, detail) VALUES (?, ?, ?, ?, ?)",
                (_iso(ts or self._clock()), level, kind, message, encoded))

    def events(self, since: datetime | None = None, min_level: str = "info") -> list[dict]:
        """Events in the order they were logged, from ``since`` (inclusive)
        and at or above ``min_level``.  Each row carries its ``id``."""
        wanted = LEVELS[LEVELS.index(min_level):]
        rows = self._rows(
            "SELECT id, ts, level, kind, message, detail FROM events "
            "WHERE (?1 IS NULL OR ts >= ?1) ORDER BY id", (_iso(since) if since else None,))
        rows = [row for row in rows if row["level"] in wanted]
        for row in rows:
            row["detail"] = None if row["detail"] is None else json.loads(row["detail"])
        return rows

    # --------------------------------------------------------------- state

    def get_state(self, key: str, default: Any = None) -> Any:
        row = self._db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return default if row is None else json.loads(row["value"])

    def set_state(self, key: str, value: Any) -> None:
        """Persist a small JSON value (risk mode, markers)."""
        with self.transaction():
            self._db.execute(
                "INSERT INTO state (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                (key, _json(value), _iso(self._clock())))

    # ----------------------------------------------------------- heartbeat

    def write_heartbeat(self, status: str, detail: Any, now: datetime) -> None:
        """Atomically replace ``heartbeat.json``; the watchdog reads it."""
        atomic_write_json(self.heartbeat_path,
                          {"ts": _iso(now), "status": status, "detail": detail})
