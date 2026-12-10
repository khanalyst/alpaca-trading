"""Risk state machine: automatic stops, operator actions, what each mode allows."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from book import risk
from book.config import CatastropheExit, RiskConfig
from book.models import UTC, AccountSnapshot, Exposure, Group, Instrument, Lot, RiskMode, Side
from book.store import Store

D1, D2 = date(2026, 12, 9), date(2026, 12, 10)
CONFIG = RiskConfig(daily_loss_stop_pct=0.02, drawdown_pause_pct=0.10)


def account(equity: float, last_equity: float = 100_000.0) -> AccountSnapshot:
    return AccountSnapshot(equity=equity, cash=equity, buying_power=2 * equity,
                           last_equity=last_equity)


@pytest.fixture
def store(tmp_path) -> Store:
    with Store(tmp_path) as journal:
        yield journal


def close_mark(store: Store, day: date, equity: float) -> None:
    store.record_equity(datetime(day.year, day.month, day.day, 21, 20, tzinfo=UTC), day, "close",
                        account(equity), Exposure())


def test_a_fresh_journal_is_running_and_allows_everything(store):
    assert risk.current_mode(store, D1) is RiskMode.RUNNING
    assert risk.evaluate(store, account(100_000.0), D1, CONFIG) == []
    assert risk.entries_allowed(RiskMode.RUNNING) == (True, "")
    assert all(risk.orders_allowed(mode) for mode in RiskMode if mode is not RiskMode.KILLED)
    assert risk.orders_allowed(RiskMode.KILLED) is False


def test_daily_loss_stop_blocks_entries_for_the_session_and_lapses_the_next(store):
    changes = risk.evaluate(store, account(97_900.0), D1, CONFIG)
    assert [(item.previous, item.mode, item.level) for item in changes] == [
        (RiskMode.RUNNING, RiskMode.DAILY_LOSS_STOP, "warning")]
    assert risk.current_mode(store, D1) is RiskMode.DAILY_LOSS_STOP
    assert risk.entries_allowed(RiskMode.DAILY_LOSS_STOP) == (False, "daily_loss_stop")
    # A recovery inside the session does not lift the stop, and nothing is repeated.
    assert risk.evaluate(store, account(99_900.0), D1, CONFIG) == []
    assert risk.current_mode(store, D1) is RiskMode.DAILY_LOSS_STOP
    # The next session it has lapsed, even before anything evaluates.
    assert risk.current_mode(store, D2) is RiskMode.RUNNING
    lapsed = risk.evaluate(store, account(98_000.0, last_equity=97_900.0), D2, CONFIG)
    assert [(item.mode, item.level) for item in lapsed] == [(RiskMode.RUNNING, "info")]
    assert store.get_state(risk.STATE_KEY)["mode"] == "running"


def test_a_loss_just_inside_the_limit_changes_nothing(store):
    assert risk.evaluate(store, account(98_001.0), D1, CONFIG) == []


def test_drawdown_pause_measures_from_the_peak_close_and_needs_acknowledgement(store):
    close_mark(store, D1, 120_000.0)
    changes = risk.evaluate(store, account(107_900.0, last_equity=108_500.0), D2, CONFIG)
    assert [(item.mode, item.level) for item in changes] == [(RiskMode.DRAWDOWN_PAUSE, "critical")]
    assert risk.entries_allowed(risk.current_mode(store, D2)) == (False, "drawdown_pause")
    assert risk.orders_allowed(risk.current_mode(store, D2)) is True
    with pytest.raises(risk.RiskError, match="ack-drawdown"):
        risk.resume(store, today=D2)
    with pytest.raises(risk.RiskError, match="equity"):
        risk.resume(store, today=D2, ack_drawdown=True)
    done = risk.resume(store, today=D2, ack_drawdown=True, equity=107_900.0)
    assert done.mode is RiskMode.RUNNING
    # The reference peak restarts at the acknowledged equity: no immediate re-trigger,
    # and a fresh 10% fall from there pauses again.
    assert risk.evaluate(store, account(107_000.0, last_equity=107_900.0), D2, CONFIG) == []
    again = risk.evaluate(store, account(97_000.0, last_equity=97_500.0), D2, CONFIG)
    assert [item.mode for item in again] == [RiskMode.DRAWDOWN_PAUSE]


def test_drawdown_takes_precedence_over_the_daily_stop_and_survives_the_next_session(store):
    close_mark(store, D1, 100_000.0)
    changes = risk.evaluate(store, account(89_000.0), D2, CONFIG)
    assert [item.mode for item in changes] == [RiskMode.DRAWDOWN_PAUSE]
    assert risk.current_mode(store, date(2026, 12, 11)) is RiskMode.DRAWDOWN_PAUSE
    assert risk.evaluate(store, account(95_000.0, 89_000.0), date(2026, 12, 11), CONFIG) == []


def test_operator_pause_resume_kill_and_unkill(store):
    assert risk.resume(store, today=D1) is None
    paused = risk.pause(store, "earnings week")
    assert (paused.mode, paused.reason, paused.level) == (RiskMode.PAUSED, "earnings week",
                                                           "warning")
    assert risk.stored_reason(store) == "earnings week"
    # Automatic rules never touch an operator state.
    assert risk.evaluate(store, account(80_000.0), D1, CONFIG) == []
    assert risk.current_mode(store, D2) is RiskMode.PAUSED
    assert risk.resume(store, today=D1).mode is RiskMode.RUNNING

    killed = risk.kill(store, "stop everything")
    assert (killed.mode, killed.level) == (RiskMode.KILLED, "critical")
    assert risk.evaluate(store, account(80_000.0), D2, CONFIG) == []
    for action in (lambda: risk.resume(store, today=D2), lambda: risk.pause(store, "x")):
        with pytest.raises(risk.RiskError, match="unkill"):
            action()
    assert risk.unkill(store).mode is RiskMode.PAUSED
    with pytest.raises(risk.RiskError, match="not killed"):
        risk.unkill(store)


def test_the_daily_stop_cannot_be_resumed_away_inside_its_session(store):
    risk.evaluate(store, account(97_000.0), D1, CONFIG)
    with pytest.raises(risk.RiskError, match="end of the session"):
        risk.resume(store, today=D1)
    assert risk.resume(store, today=D2).mode is RiskMode.RUNNING


def test_the_mode_survives_a_restart_and_every_change_is_journalled(tmp_path):
    with Store(tmp_path) as first:
        risk.kill(first, "operator")
    with Store(tmp_path) as second:
        assert risk.current_mode(second, D2) is RiskMode.KILLED
        events = [row for row in second.events() if row["kind"] == "risk_mode"]
        assert len(events) == 1 and events[0]["level"] == "critical"
        assert events[0]["detail"] == {"from": "running", "to": "killed"}


def lot(symbol: str, side: Side, entry: float) -> Lot:
    return Lot(f"lot-{symbol}", "s", symbol, side, 10, D1, entry)


def test_catastrophe_exits_respect_side_group_and_disabled_thresholds():
    instruments = {"AAPL": Instrument("AAPL", Group.STOCK), "MSFT": Instrument("MSFT", Group.STOCK),
                   "SPY": Instrument("SPY", Group.INDEX_ETF),
                   "XLF": Instrument("XLF", Group.SECTOR_ETF)}
    lots = [lot("AAPL", Side.LONG, 100.0), lot("MSFT", Side.SHORT, 100.0),
            lot("SPY", Side.LONG, 100.0), lot("XLF", Side.LONG, 100.0),
            lot("GONE", Side.LONG, 100.0)]
    config = RiskConfig(catastrophe_exit=CatastropheExit(sector_etf=0.05))
    prices = {"AAPL": 85.0, "MSFT": 115.0, "SPY": 50.0, "XLF": 94.0, "GONE": 1.0}
    hits = risk.catastrophe_exits(lots, prices, instruments, config)
    assert [(item.symbol, round(move, 4)) for item, move in hits] == [
        ("AAPL", 0.15), ("MSFT", 0.15), ("XLF", 0.06)]
    calm = {"AAPL": 85.5, "MSFT": 114.0, "SPY": 50.0, "XLF": 96.0}
    assert risk.catastrophe_exits(lots, calm, instruments, config) == []
    # A favourable move, however large, and a missing price never trigger.
    assert risk.catastrophe_exits(lots, {"AAPL": 300.0, "MSFT": 10.0}, instruments, config) == []
