"""Journal tests: every Store API, restart safety and the file helpers."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import date, datetime, timedelta

import pytest

from book.models import (UTC, AccountSnapshot, Action, BrokerOrder, Decision, Exposure, Lot,
                         OrderRequest, Quote, Side)
from book.store import (SCHEMA_VERSION, Store, StoreError, atomic_write_json, read_heartbeat)

DAY = date(2026, 12, 10)
T0 = datetime(2026, 12, 10, 20, 44, tzinfo=UTC)


class Ticker:
    """A clock that advances one second per reading."""

    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "runtime", clock=Ticker()) as item:
        yield item


def start(store: Store, kind: str = "close", day: date = DAY) -> dict:
    return store.start_run(kind, day, config_fingerprint="cfg1", code_version="abc123")


def decision(symbol="SPY", action=Action.ENTER_LONG, *, sleeve="etf_dip_buy", qty=10,
             lot_id=None, ref_price=500.0) -> Decision:
    return Decision(sleeve=sleeve, symbol=symbol, action=action, side=Side.LONG, qty=qty,
                    ref_price=ref_price, reason="rsi2_below_10", detail="Entered.", strength=4.5,
                    lot_id=lot_id, signal={"rsi": 5.5})


def lot(symbol="SPY", qty=10, *, sleeve="etf_dip_buy", side=Side.LONG, price=500.0) -> Lot:
    return Lot(lot_id=Store.new_lot_id(DAY, sleeve, symbol), sleeve=sleeve, symbol=symbol,
               side=side, qty=qty, entry_date=DAY, entry_price=price, benchmark_entry_price=600.0)


def test_creates_directory_and_wal_database(tmp_path):
    target = tmp_path / "deep" / "runtime"
    with Store(target) as store:
        assert store.db_path == target / "journal.sqlite3" and store.db_path.exists()
        raw = sqlite3.connect(store.db_path)
        assert raw.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert raw.execute("SELECT version FROM schema_version").fetchone()[0] == SCHEMA_VERSION
        raw.close()
        assert store._db.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_refuses_unknown_schema_version_and_foreign_database(tmp_path):
    Store(tmp_path / "a").close()
    raw = sqlite3.connect(tmp_path / "a" / "journal.sqlite3")
    raw.execute("UPDATE schema_version SET version = 99")
    raw.commit()
    raw.close()
    with pytest.raises(StoreError, match="schema version 99"):
        Store(tmp_path / "a")

    (tmp_path / "b").mkdir()
    raw = sqlite3.connect(tmp_path / "b" / "journal.sqlite3")
    raw.execute("CREATE TABLE something (x)")
    raw.commit()
    raw.close()
    with pytest.raises(StoreError, match="not a book journal"):
        Store(tmp_path / "b")


def test_runs_are_unique_per_kind_and_session(store):
    first = start(store)
    assert first["run_id"] == "close-2026-12-10" and first["status"] == "running"
    assert first["resumed"] is False and first["finished_at"] is None
    store.finish_run(first["run_id"], "done", "3 orders")

    again = store.start_run("close", DAY, config_fingerprint="other", code_version="zzz")
    assert again["resumed"] is True and again["status"] == "done"
    assert again["detail"] == "3 orders" and again["config_fingerprint"] == "cfg1"
    assert again["finished_at"] is not None

    assert start(store, "reconcile")["resumed"] is False
    assert start(store, "monitor")["resumed"] is False
    assert start(store, "monitor")["resumed"] is True       # monitor cycles share one row
    assert start(store, "close", date(2026, 12, 11))["resumed"] is False

    assert store.get_run("close", DAY)["status"] == "done"
    assert store.get_run("close", date(2026, 12, 12)) is None
    assert [row["run_id"] for row in store.list_runs(kind="close")] == [
        "close-2026-12-10", "close-2026-12-11"]
    assert [row["run_id"] for row in store.list_runs(since=date(2026, 12, 11))] == [
        "close-2026-12-11"]
    assert len(store.list_runs()) == 4
    with pytest.raises(KeyError):
        store.finish_run("close-1999-01-01", "done")


def test_decisions_round_trip_and_rerun_replaces(store):
    run = start(store)
    skip = Decision(sleeve="etf_rally_fade", symbol="XLF", action=Action.SKIP, side=Side.SHORT,
                    qty=0, ref_price=float("nan"), reason="no_price")
    quotes = {"SPY": Quote("SPY", 499.95, 500.05, T0), "XLF": Quote("XLF", 0.0, 0.0, T0)}
    store.record_decisions(run["run_id"], DAY, [decision(), skip, decision("QQQ")], quotes,
                           {"SPY": "bk-20261210-close-SPY-b", "XLF": "ignored-for-skips"})
    rows = store.decisions(session_date=DAY)
    assert [row["decision_id"] for row in rows] == [
        "2026-12-10/etf_dip_buy/SPY/enter_long", "2026-12-10/etf_rally_fade/XLF/skip",
        "2026-12-10/etf_dip_buy/QQQ/enter_long"]
    spy, xlf, qqq = rows
    assert spy["client_order_id"] == "bk-20261210-close-SPY-b" and spy["signal"] == {"rsi": 5.5}
    assert spy["bid"] == 499.95 and spy["ask"] == 500.05
    assert spy["spread_bps"] == pytest.approx(2.0, abs=1e-6)
    assert (spy["action"], spy["side"], spy["qty"], spy["ref_price"]) == (
        "enter_long", "long", 10, 500.0)
    assert xlf["client_order_id"] is None and xlf["ref_price"] is None
    assert xlf["spread_bps"] is None                       # NaN spread stored as null
    assert qqq["bid"] is None and qqq["client_order_id"] is None
    json.dumps(rows)                                       # JSON-ready as returned

    store.record_decisions(run["run_id"], DAY, [decision("IWM")])
    assert [row["symbol"] for row in store.decisions()] == ["IWM"]
    assert store.decisions(session_date=date(2026, 12, 9)) == []
    assert store.decisions(since=date(2026, 12, 11)) == []
    assert len(store.decisions(since=DAY)) == 1

    with pytest.raises(sqlite3.IntegrityError):            # a run must exist first
        store.record_decisions("close-1999-01-01", DAY, [decision()])


def test_order_intent_is_write_ahead_and_idempotent(store):
    run = start(store)
    request = OrderRequest("bk-20261210-close-SPY-b", "SPY", "buy", 7)
    parts = [decision(qty=10), decision(action=Action.EXIT, sleeve="etf_weak_close", qty=3,
                                        lot_id="20261209-etf_weak_close-SPY")]
    quote = Quote("SPY", 499.9, 500.1, T0)
    store.record_order_intent(run["run_id"], DAY, request, ref_price=500.0, quote=quote,
                              parts=parts)
    row = store.orders(session_date=DAY)[0]
    assert row["status"] == "intent" and row["filled_qty"] == 0 and row["broker_order_id"] == ""
    assert (row["symbol"], row["side"], row["qty"], row["type"], row["time_in_force"]) == (
        "SPY", "buy", 7, "market", "cls")
    assert (row["ref_price"], row["bid"], row["ask"]) == (500.0, 499.9, 500.1)
    assert store.orders(open_only=True) == [row]
    assert store.order_parts(request.client_order_id) == parts

    filled = BrokerOrder(client_order_id=request.client_order_id, broker_order_id="b-1",
                         symbol="SPY", side="buy", qty=7, type="market", time_in_force="cls",
                         status="filled", filled_qty=7, filled_avg_price=501.25,
                         submitted_at=T0, filled_at=T0 + timedelta(minutes=16))
    store.update_order(filled, official_close=501.2)

    # A second intent for the same id must not reset what the broker reported.
    store.record_order_intent(run["run_id"], DAY, request, ref_price=1.0, parts=())
    row = store.orders()[0]
    assert row["status"] == "filled" and row["filled_avg_price"] == 501.25
    assert row["official_close"] == 501.2 and row["ref_price"] == 500.0
    assert row["submitted_at"] == "2026-12-10T20:44:00+00:00"
    assert row["filled_at"] == "2026-12-10T21:00:00+00:00"
    assert store.orders(open_only=True) == []
    assert len(store.order_parts(request.client_order_id)) == 2

    store.update_order(filled)                              # official close is kept
    assert store.orders()[0]["official_close"] == 501.2

    assert store.orders()[0]["settled_at"] is None
    with pytest.raises(RuntimeError):                       # lots and marker move together
        with store.transaction():
            store.open_lot(lot("SPY", 7), order_id=request.client_order_id)
            store.mark_settled(request.client_order_id)
            raise RuntimeError("crash while settling")
    assert store.orders()[0]["settled_at"] is None and store.open_lots() == []
    with store.transaction():
        store.open_lot(lot("SPY", 7), order_id=request.client_order_id)
        store.mark_settled(request.client_order_id)
    stamp = store.orders()[0]["settled_at"]
    assert stamp is not None and store.net_positions() == {"SPY": 7}
    store.mark_settled(request.client_order_id)             # the first stamp stands
    assert store.orders()[0]["settled_at"] == stamp
    assert store.orders(since=date(2026, 12, 11)) == []
    assert store.orders(session_date=date(2026, 12, 9)) == []


def test_order_status_helpers_and_unknown_orders(store):
    run = start(store)
    request = OrderRequest("bk-20261210-close-XLF-s", "XLF", "sell", 20, type="limit",
                           time_in_force="day", limit_price=41.5)
    store.record_order_intent(run["run_id"], DAY, request, ref_price=41.6)
    store.mark_order(request.client_order_id, "rejected", reject_reason="not shortable")
    row = store.orders()[0]
    assert (row["status"], row["reject_reason"], row["limit_price"]) == (
        "rejected", "not shortable", 41.5)

    # A later broker view without a reason keeps the reason already known.
    store.update_order(BrokerOrder(request.client_order_id, "b-2", "XLF", "sell", 20, "limit",
                                   "day", "rejected"))
    assert store.orders()[0]["reject_reason"] == "not shortable"
    assert store.order_parts(request.client_order_id) == []

    working = OrderRequest("bk-20261210-close-QQQ-b", "QQQ", "buy", 1)
    store.record_order_intent(run["run_id"], DAY, working, ref_price=400.0)
    store.update_order(BrokerOrder(working.client_order_id, "b-3", "QQQ", "buy", 1, "market",
                                   "cls", "accepted"))
    assert [item["client_order_id"] for item in store.orders(open_only=True)] == [
        working.client_order_id]

    ghost = BrokerOrder("bk-ghost", "b-9", "SPY", "buy", 1, "market", "cls", "new")
    with pytest.raises(KeyError):
        store.update_order(ghost)
    with pytest.raises(KeyError):
        store.mark_order("bk-ghost", "rejected")
    with pytest.raises(KeyError):
        store.order_parts("bk-ghost")
    with pytest.raises(KeyError):
        store.mark_settled("bk-ghost")


def test_lots_open_close_and_net_positions(store):
    assert Store.new_lot_id(DAY, "etf_dip_buy", "SPY") == "20261210-etf_dip_buy-SPY"
    long_lot = lot("SPY", 10)
    short_lot = lot("XLF", 40, sleeve="etf_rally_fade", side=Side.SHORT, price=41.0)
    other = lot("SPY", 5, sleeve="etf_weak_close")
    for item in (long_lot, short_lot, other):
        store.open_lot(item, order_id="bk-20261210-close-x")
    store.open_lot(long_lot, order_id="bk-again")           # repeat is a no-op
    assert store.open_lots() == [long_lot, short_lot, other]      # by entry date, then id
    assert store.open_lots(sleeve="etf_rally_fade") == [short_lot]
    assert store.net_positions() == {"SPY": 15, "XLF": -40}
    assert store.get_lot(long_lot.lot_id) == long_lot and store.get_lot("nope") is None

    exit_day = date(2026, 12, 14)
    closed = store.close_lot(short_lot.lot_id, 40, exit_date=exit_day, exit_price=40.0,
                             exit_reason="close_below_exit_sma", benchmark_exit_price=605.0,
                             order_id="bk-20261214-close-XLF-b")
    assert closed.lot_id == short_lot.lot_id and not closed.is_open
    assert (closed.exit_date, closed.exit_price, closed.exit_reason) == (
        exit_day, 40.0, "close_below_exit_sma")
    assert closed.benchmark_exit_price == 605.0 and closed.benchmark_entry_price == 600.0
    assert store.net_positions() == {"SPY": 15}
    assert store.closed_lots() == [closed]
    assert store.closed_lots(since=exit_day) == [closed]
    assert store.closed_lots(since=date(2026, 12, 15)) == []

    with pytest.raises(StoreError, match="already closed"):
        store.close_lot(short_lot.lot_id, 1, exit_date=exit_day, exit_price=1.0, exit_reason="x")
    with pytest.raises(KeyError):
        store.close_lot("nope", 1, exit_date=exit_day, exit_price=1.0, exit_reason="x")
    with pytest.raises(ValueError):
        store.close_lot(long_lot.lot_id, 11, exit_date=exit_day, exit_price=1.0, exit_reason="x")
    with pytest.raises(StoreError, match="already used"):
        store.open_lot(lot("SPY", 3, side=Side.SHORT))
    with pytest.raises(ValueError):
        store.open_lot(closed)


def test_partial_close_splits_the_lot(store):
    whole = lot("SPY", 10)
    store.open_lot(whole, order_id="bk-in")
    day1, day2 = date(2026, 12, 11), date(2026, 12, 14)
    part1 = store.close_lot(whole.lot_id, 4, exit_date=day1, exit_price=505.0,
                            exit_reason="max_hold", order_id="bk-out-1")
    assert part1.lot_id == "20261210-etf_dip_buy-SPY.p1" and part1.qty == 4
    assert part1.entry_price == 500.0 and part1.entry_date == DAY and part1.exit_date == day1
    remainder = store.open_lots()
    assert [(item.lot_id, item.qty, item.is_open) for item in remainder] == [
        (whole.lot_id, 6, True)]
    assert store.net_positions() == {"SPY": 6}

    part2 = store.close_lot(whole.lot_id, 1, exit_date=day2, exit_price=506.0,
                            exit_reason="max_hold")
    assert part2.lot_id.endswith(".p2") and part2.qty == 1
    last = store.close_lot(whole.lot_id, 5, exit_date=day2, exit_price=507.0,
                           exit_reason="max_hold")
    assert last.lot_id == whole.lot_id and last.qty == 5
    assert store.open_lots() == [] and store.net_positions() == {}
    assert sorted(item.qty for item in store.closed_lots()) == [1, 4, 5]
    assert sum(item.qty for item in store.closed_lots()) == whole.qty


def test_transaction_groups_writes_and_rolls_back(store):
    store.open_lot(lot("SPY", 10))
    with pytest.raises(RuntimeError, match="boom"):
        with store.transaction():
            store.close_lot("20261210-etf_dip_buy-SPY", 4, exit_date=DAY, exit_price=1.0,
                            exit_reason="x")
            store.set_state("marker", 1)
            raise RuntimeError("boom")
    assert [item.qty for item in store.open_lots()] == [10]
    assert store.closed_lots() == [] and store.get_state("marker") is None

    with store.transaction():
        store.set_state("marker", 2)
        store.log_event("info", "test", "inside")
    assert store.get_state("marker") == 2 and len(store.events()) == 1


def test_equity_marks(store):
    assert store.peak_equity() is None and store.equity_closes() == []
    account = AccountSnapshot(equity=100_500.0, cash=60_000.0, buying_power=150_000.0,
                              last_equity=100_000.0)
    exposure = Exposure(long=0.3, short=0.1)
    store.record_equity(T0, DAY, "intraday", account, exposure)
    store.record_equity(T0, DAY, "intraday", account, exposure)
    assert store.peak_equity() is None                     # intraday marks do not count
    store.record_equity(T0, DAY, "close", account, exposure)
    better = AccountSnapshot(equity=101_000.0, cash=60_000.0, buying_power=1.0, last_equity=1.0)
    store.record_equity(T0 + timedelta(minutes=1), DAY, "close", better, exposure)   # upsert
    worse = AccountSnapshot(equity=99_000.0, cash=1.0, buying_power=1.0, last_equity=101_000.0)
    store.record_equity(T0 + timedelta(days=1), date(2026, 12, 11), "close", worse, Exposure())
    closes = store.equity_closes()
    assert [(row["session_date"], row["equity"]) for row in closes] == [
        ("2026-12-10", 101_000.0), ("2026-12-11", 99_000.0)]
    assert closes[0]["long"] == 0.3 and closes[0]["short"] == 0.1 and closes[1]["long"] == 0.0
    assert store.peak_equity() == 101_000.0
    assert store.peak_equity(since=date(2026, 12, 11)) == 99_000.0
    assert store.peak_equity(since=date(2026, 12, 12)) is None
    rows = store._db.execute("SELECT COUNT(*) FROM equity WHERE kind = 'intraday'").fetchone()
    assert rows[0] == 2
    with pytest.raises(ValueError):
        store.record_equity(T0, DAY, "hourly", account, exposure)
    with pytest.raises(ValueError, match="timezone-aware"):
        store.record_equity(datetime(2026, 12, 10, 16, 0), DAY, "close", account, exposure)


def test_events_filter_by_time_and_level(store):
    store.log_event("info", "run", "started", ts=T0)
    store.log_event("warning", "data", "feed fell back", {"feed": "iex", "when": DAY},
                    ts=T0 + timedelta(minutes=1))
    store.log_event("critical", "reconcile", "mismatch", ts=T0 + timedelta(minutes=2))
    store.log_event("loud", "odd", "unknown level")         # clock time, stored as a warning
    rows = store.events()
    assert [row["message"] for row in rows] == ["started", "feed fell back", "mismatch",
                                                "unknown level"]
    assert rows[1]["detail"] == {"feed": "iex", "when": "2026-12-10"} and rows[0]["detail"] is None
    assert rows[3]["level"] == "warning"
    assert rows[0]["ts"] == "2026-12-10T20:44:00+00:00" and rows[0]["id"] < rows[1]["id"]
    assert [row["kind"] for row in store.events(min_level="warning")] == ["data", "reconcile",
                                                                        "odd"]
    assert [row["kind"] for row in store.events(min_level="critical")] == ["reconcile"]
    assert [row["kind"] for row in store.events(since=T0 + timedelta(minutes=1))] == [
        "data", "reconcile"]                                # "odd" was stamped by the clock


def test_state_holds_json_values(store):
    assert store.get_state("risk_mode") is None
    assert store.get_state("risk_mode", "running") == "running"
    store.set_state("risk_mode", "paused")
    store.set_state("risk_mode", "drawdown_pause")
    store.set_state("marker", {"session": DAY, "ids": [1, 2]})
    assert store.get_state("risk_mode") == "drawdown_pause"
    assert store.get_state("marker") == {"session": "2026-12-10", "ids": [1, 2]}


def test_journal_survives_a_restart(tmp_path):
    with Store(tmp_path / "runtime", clock=Ticker()) as first:
        run = start(first)
        request = OrderRequest("bk-20261210-close-SPY-b", "SPY", "buy", 10)
        first.record_order_intent(run["run_id"], DAY, request, ref_price=500.0,
                                  parts=[decision()])
        first.open_lot(lot("QQQ", 3))
        first.set_state("risk_mode", "paused")
        first.log_event("warning", "run", "interrupted")
    with Store(tmp_path / "runtime", clock=Ticker()) as second:
        resumed = start(second)
        assert resumed["resumed"] is True and resumed["status"] == "running"
        pending = second.orders(open_only=True)
        assert [row["status"] for row in pending] == ["intent"]
        assert second.order_parts(pending[0]["client_order_id"]) == [decision()]
        assert second.net_positions() == {"QQQ": 3}
        assert second.get_state("risk_mode") == "paused"
        assert [row["message"] for row in second.events()] == ["interrupted"]


def test_reader_is_not_blocked_by_an_open_write_transaction(tmp_path):
    seen: dict[str, object] = {}

    def read() -> None:
        with Store(tmp_path / "runtime") as reader:
            seen["state"] = reader.get_state("marker")
            seen["lots"] = reader.net_positions()

    with Store(tmp_path / "runtime") as writer:
        writer.set_state("marker", "committed")
        with writer.transaction():
            writer.set_state("marker", "uncommitted")
            writer.open_lot(lot("SPY", 10))
            thread = threading.Thread(target=read)
            thread.start()
            thread.join(timeout=5)
            assert not thread.is_alive()
        assert seen == {"state": "committed", "lots": {}}
        assert writer.get_state("marker") == "uncommitted"


def test_heartbeat_and_atomic_json(store, tmp_path):
    assert read_heartbeat(store.heartbeat_path) is None
    store.write_heartbeat("ok", {"mode": "running", "orders": 3}, T0)
    assert read_heartbeat(store.heartbeat_path) == {
        "ts": "2026-12-10T20:44:00+00:00", "status": "ok",
        "detail": {"mode": "running", "orders": 3}}
    store.write_heartbeat("paused", "operator pause", T0 + timedelta(minutes=5))
    assert read_heartbeat(store.heartbeat_path)["status"] == "paused"
    assert sorted(path.name for path in store.runtime_dir.iterdir()
                  if not path.name.startswith("journal")) == ["heartbeat.json"]

    target = tmp_path / "outbox" / "2026-12-10" / "decision.json"
    atomic_write_json(target, {"schema": 1, "day": DAY, "nan": float("nan"), "side": Side.LONG})
    assert json.loads(target.read_text()) == {"schema": 1, "day": "2026-12-10", "nan": None,
                                              "side": "long"}
    with pytest.raises(ValueError):                         # infinity is not valid JSON
        atomic_write_json(target, {"bad": float("inf")})
    assert json.loads(target.read_text())["schema"] == 1    # the old file is intact
    assert [path.name for path in target.parent.iterdir()] == ["decision.json"]

    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    assert read_heartbeat(broken) is None
    broken.write_text("[1, 2]")
    assert read_heartbeat(broken) is None


def test_code_version_prefers_the_build_stamp():
    from book.version import code_version
    assert code_version({"BOOK_BUILD_COMMIT": " abc1234 "}) == "abc1234"
    fallback = code_version({})                             # git commit, or "unknown"
    assert isinstance(fallback, str) and fallback and "\n" not in fallback


def test_numpy_values_from_the_trading_logic_are_journalled(store, tmp_path):
    import numpy as np
    run = start(store)
    noisy = Decision(sleeve="etf_dip_buy", symbol="SPY", action=Action.ENTER_LONG, side=Side.LONG,
                     qty=np.int64(10), ref_price=np.float64(500.0), reason="rsi2_below_10",
                     strength=np.float64(4.5),
                     signal={"rsi": np.float64(5.5), "bars": np.int64(300), "ok": np.bool_(True),
                             "nan": np.float64("nan")})
    store.record_decisions(run["run_id"], DAY, [noisy])
    row = store.decisions()[0]
    assert row["signal"] == {"rsi": 5.5, "bars": 300, "ok": True, "nan": None} and row["qty"] == 10
    request = OrderRequest("bk-20261210-close-SPY-b", "SPY", "buy", 10)
    store.record_order_intent(run["run_id"], DAY, request, ref_price=np.float64(500.0),
                              parts=[noisy])
    assert store.order_parts(request.client_order_id)[0].signal["bars"] == 300
    store.open_lot(Lot("L1", "etf_dip_buy", "SPY", Side.LONG, np.int64(10), DAY,
                       np.float64(500.0)))
    closed = store.close_lot("L1", np.int64(10), exit_date=DAY, exit_price=np.float64(501.0),
                             exit_reason="x", benchmark_exit_price=np.float64(600.0))
    assert (closed.qty, closed.exit_price, closed.benchmark_exit_price) == (10, 501.0, 600.0)
    store.log_event("info", "run", "sizes", {"count": np.int64(3)})
    store.set_state("marker", {"equity": np.float64(1.5)})
    assert store.events()[0]["detail"] == {"count": 3} and store.get_state("marker") == {
        "equity": 1.5}
    atomic_write_json(tmp_path / "packet.json", {"qty": np.int64(7), "price": np.float64(1.25)})
    assert json.loads((tmp_path / "packet.json").read_text()) == {"qty": 7, "price": 1.25}


def test_an_undefined_exposure_is_stored_as_zero_with_an_event(store):
    wiped = AccountSnapshot(equity=0.0, cash=0.0, buying_power=0.0, last_equity=100_000.0)
    store.record_equity(T0, DAY, "close", wiped, Exposure(long=float("nan"), short=float("nan")))
    (mark,) = store.equity_closes()
    assert (mark["equity"], mark["long"], mark["short"]) == (0.0, 0.0, 0.0)
    assert [row["kind"] for row in store.events()] == ["exposure_undefined"]
