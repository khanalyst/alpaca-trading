"""The daily cycles against the simulator: close run, reconcile run, monitor,
risk modes, and the service loop."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from book import execution, report, risk, runner
from book.models import Exposure, ProvisionalBar, RiskMode, Side
from book.sim import SimBroker, SimMarketData
from book.store import Store, read_heartbeat
from tests.test_execution import BARS as SMALL_BARS
from tests.test_execution import (D2, Dies, Env, FlakyBroker, Ghost, RejectingBroker,
                                  Unanswering, at, enter, held_lot, leave, make_bars, make_config,
                                  plan_of, scenario_bars, scenario_days)

BARS = scenario_bars()
A, B, C, D = scenario_days(BARS)


@pytest.fixture
def env(tmp_path) -> Env:
    built = Env.build(tmp_path, scenario_bars())
    yield built
    built.store.close()


def close(env: Env, day: date, hour: int = 15, minute: int = 44, **swap) -> dict:
    return runner.run_close(env.go(day, hour, minute), **{**env.deps(), **swap})


def reconcile(env: Env, day: date, hour: int = 16, minute: int = 20, **swap) -> dict:
    return runner.run_reconcile(env.go(day, hour, minute), **{**env.deps(), **swap})


def session(env: Env, day: date) -> tuple[dict, dict]:
    return close(env, day), reconcile(env, day)


def decisions(env: Env, day: date) -> dict[tuple[str, str], tuple[str, int, str]]:
    return {(row["sleeve"], row["symbol"]): (row["action"], row["qty"], row["reason"])
            for row in env.store.decisions(day)}


def sim_orders(env: Env, day: date) -> dict[str, tuple]:
    prefix = f"bk-{day:%Y%m%d}"
    return {key: (order.side, order.qty, order.type, order.time_in_force, order.status)
            for key, order in env.world.orders.items() if key.startswith(prefix)}


# --------------------------------------------------------------------------
# Close run
# --------------------------------------------------------------------------

def test_happy_path_long_and_short_over_four_sessions(env):
    first, booked = session(env, A)
    assert (first["status"], first["entries"], first["orders"]) == ("completed", 2, 2)
    assert sim_orders(env, A) == {
        "bk-20251126-close-SPY-b": ("buy", 80, "market", "cls", "filled"),
        "bk-20251126-close-QQQ-s": ("sell", 10, "market", "cls", "filled")}
    assert (booked["status"], booked["opened_lots"]) == ("completed", 2)
    assert env.store.net_positions() == {"QQQ": -10, "SPY": 80} == env.world.positions
    session(env, B)
    assert decisions(env, B) == {
        ("etf_dip_buy", "XLF"): ("enter_long", 204, "rsi2_below_10"),
        ("etf_dip_buy", "SPY"): ("skip", 0, "cap_per_symbol"),
        ("stock_dip_buy", "AAPL"): ("enter_long", 5, "rsi2_below_10")}
    third, booked = session(env, C)
    assert (third["exits"], third["entries"], booked["closed_lots"]) == (4, 0, 4)
    assert decisions(env, C)[("index_weak_close", "QQQ")] == ("skip", 0, "opposite_position")
    session(env, D)
    assert env.store.open_lots() == [] and env.world.positions == {}
    trades = {(lot.sleeve, lot.symbol, lot.side.value, lot.qty, lot.entry_date, lot.exit_date,
               lot.exit_reason) for lot in env.store.closed_lots()}
    assert trades == {
        ("index_weak_close", "SPY", "long", 80, A, C, "time_exit"),
        ("index_rally_fade", "QQQ", "short", 10, A, C, "close_below_exit_sma"),
        ("etf_dip_buy", "XLF", "long", 204, B, C, "close_above_exit_sma"),
        ("stock_dip_buy", "AAPL", "long", 5, B, C, "close_above_exit_sma")}
    # Fills at the official close; every lot carries the benchmark's close on both legs.
    lot = next(item for item in env.store.closed_lots() if item.symbol == "XLF")
    spy = BARS["SPY"]["close"]
    assert lot.entry_price == pytest.approx(BARS["XLF"]["close"].loc[pd.Timestamp(B)])
    assert (lot.benchmark_entry_price, lot.benchmark_exit_price) == pytest.approx(
        (spy.loc[pd.Timestamp(B)], spy.loc[pd.Timestamp(C)]))
    # Journal bookkeeping: runs, equity marks, the evaluation clock, the outbox.
    assert [row["status"] for row in env.store.list_runs("close")] == ["completed"] * 4
    assert [row["status"] for row in env.store.list_runs("reconcile")] == ["completed"] * 4
    assert [row["session_date"] for row in env.store.equity_closes()] == [
        day.isoformat() for day in (A, B, C, D)]
    assert env.store.get_state(runner.EVALUATION_START_KEY) == A.isoformat()
    for day in (A, B, C, D):
        folder = env.store.runtime_dir / "outbox" / day.isoformat()
        assert (folder / "decision.json").exists() and (folder / "close.json").exists()
    assert env.notifier.titles("critical") == [] and env.notifier.titles("warning") == []
    assert env.notifier.titles("info")[:2] == [f"Close run {A}", f"Reconciled {A}"]


def test_a_second_close_run_returns_the_first_and_sends_nothing(env):
    first = close(env, B)
    before = dict(env.world.orders)
    again = close(env, B, 15, 46)
    assert again == {**first, "already_completed": True}
    assert env.world.orders == before and len(env.store.orders(B)) == 4
    # Even after the window has closed the completed run is simply reported.
    assert close(env, B, 15, 58)["already_completed"] is True
    assert env.notifier.titles("critical") == []


@pytest.mark.parametrize("after", [False, True])
def test_a_crash_around_submission_is_resumed_without_duplicates(env, after):
    broker = FlakyBroker(env.world, after=after, error=RuntimeError)
    failed = close(env, B, broker=broker)
    assert failed["status"] == "failed" and "connection lost" in failed["error"]
    assert env.store.get_run("close", B)["status"] == "failed"
    assert env.notifier.titles("critical") == ["Close run failed"]
    planned = env.store.decisions(B)
    env.world.set_drift_bps(40.0)                       # prices have moved since the decision
    resumed = close(env, B, 15, 46, broker=broker)
    assert (resumed["status"], resumed["entries"], resumed["orders"]) == ("completed", 4, 4)
    assert broker.submissions == 4
    assert sim_orders(env, B) == {
        "bk-20251127-close-AAPL-b": ("buy", 5, "market", "cls", "accepted"),
        "bk-20251127-close-QQQ-s": ("sell", 10, "market", "cls", "accepted"),
        "bk-20251127-close-SPY-b": ("buy", 81, "market", "cls", "accepted"),
        "bk-20251127-close-XLF-b": ("buy", 204, "market", "cls", "accepted")}
    # The resumed run sends the decisions it journalled, not a fresh set.
    again = env.store.decisions(B)
    assert [(row["decision_id"], row["qty"], row["ref_price"]) for row in again] == [
        (row["decision_id"], row["qty"], row["ref_price"]) for row in planned]
    assert reconcile(env, B)["opened_lots"] == 4
    assert execution.reconcile_positions(env.store, env.broker) == []


def test_a_crash_after_the_decision_but_before_any_order_is_resumed(env, monkeypatch):
    calls = {"n": 0}
    real = execution.submit_plan

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("power cut")
        return real(*args, **kwargs)

    monkeypatch.setattr(execution, "submit_plan", flaky)
    assert close(env, B)["status"] == "failed"
    assert env.store.orders(B) == [] and len(env.store.decisions(B)) == 5
    assert close(env, B, 15, 45)["orders"] == 4 and len(env.world.orders) == 4


@pytest.mark.parametrize("hour, minute", [(15, 56), (15, 59)])
def test_too_late_refuses_to_trade_and_alerts(env, hour, minute):
    result = close(env, B, hour, minute)
    assert result["status"] == "too_late"
    assert env.world.orders == {} and env.store.get_run("close", B) is None
    assert env.notifier.titles("critical") == ["Missed close run"]


def test_between_the_cls_cutoff_and_the_deadline_orders_are_limits(env):
    result = close(env, B, 15, 52)
    assert result["status"] == "completed"
    assert {order[2:4] for order in sim_orders(env, B).values()} == {("limit", "day")}
    assert reconcile(env, B)["opened_lots"] == 4


@pytest.mark.parametrize("day, hour, minute", [(B, 9, 29), (B, 16, 0), (B, 19, 5), (B, 23, 30),
                                               (date(2025, 11, 29), 15, 44)])
def test_outside_the_session_nothing_happens(env, day, hour, minute):
    assert close(env, day, hour, minute) == {"status": "not_in_session"}
    assert env.world.orders == {} and env.store.list_runs() == []
    assert env.notifier.sent == []


def test_an_early_close_moves_every_deadline(tmp_path):
    def outcome(hour: int, minute: int) -> tuple[str, set]:
        env = Env.build(tmp_path / f"{hour}{minute}", scenario_bars(), early_closes=[B])
        result = close(env, B, hour, minute)
        env.store.close()
        return result["status"], {order[2:4] for order in sim_orders(env, B).values()}

    assert outcome(12, 44) == ("completed", {("market", "cls")})
    assert outcome(12, 50) == ("completed", {("limit", "day")})     # cls cutoff is 12:49
    assert outcome(12, 56) == ("too_late", set())
    assert outcome(15, 44) == ("not_in_session", set())


def test_partial_entry_and_an_unfilled_exit_that_is_retried_next_session(env):
    session(env, A)
    close(env, B)
    env.world.partial_fill_next("XLF", 0.5)
    reconcile(env, B)
    assert {lot.symbol: lot.qty for lot in env.store.open_lots()}["XLF"] == 102
    close(env, C)
    env.world.partial_fill_next("AAPL", 0.0)
    env.world.partial_fill_next("SPY", 0.25)
    booked = reconcile(env, C)
    assert sorted(booked["unfilled_exits"]) == ["20251126-index_weak_close-SPY",
                                                "20251127-stock_dip_buy-AAPL"]
    assert {lot.symbol: lot.qty for lot in env.store.open_lots()} == {"AAPL": 5, "SPY": 60}
    assert env.store.orders(C)[0]["status"] in ("expired", "filled")
    level, title, body = env.notifier.sent[-1]
    assert (level, title) == ("warning", f"Reconciled {C}") and "Exits not filled" in body
    assert booked["mismatches"] == []
    # The next session judges the lots again and gets them out.
    last, booked = session(env, D)
    assert decisions(env, D) == {
        ("index_weak_close", "SPY"): ("exit", 60, "time_exit"),
        ("stock_dip_buy", "AAPL"): ("exit", 5, "close_above_exit_sma")}
    assert env.store.open_lots() == [] and env.world.positions == {}
    exits = {(lot.symbol, lot.qty, lot.exit_date) for lot in env.store.closed_lots()}
    assert {("SPY", 20, C), ("SPY", 60, D), ("AAPL", 5, D), ("XLF", 102, C)} <= exits


def test_an_internal_cross_with_zero_net_needs_no_order(tmp_path):
    bars = scenario_bars()
    stamp = pd.Timestamp(B)
    bars["SPY"].loc[stamp, "low"] = bars["SPY"].loc[stamp, "close"] * 0.9   # not a weak close
    env = Env.build(tmp_path, bars)
    now = env.go(B, 15, 44)
    qty = int(100_000 * 0.10 // env.world.price("SPY"))
    lot = held_lot(env, "SPY", qty, sleeve="index_weak_close", price=120.0,
                   entry_date=bars["SPY"].index[-10].date())
    result = runner.run_close(now, **env.deps())
    assert decisions(env, B)[("index_weak_close", "SPY")] == ("exit", qty, "time_exit")
    assert decisions(env, B)[("etf_dip_buy", "SPY")] == ("enter_long", qty, "rsi2_below_10")
    assert result["orders"] == 3 and not any("SPY" in key for key in env.world.orders)
    booked = reconcile(env, B)
    assert (booked["opened_lots"], booked["closed_lots"], booked["mismatches"]) == (4, 1, [])
    close_price = float(bars["SPY"].loc[stamp, "close"])
    assert env.store.get_lot(lot.lot_id).exit_price == pytest.approx(close_price)
    assert env.store.get_lot("20251127-etf_dip_buy-SPY").entry_price == pytest.approx(close_price)
    assert env.world.positions["SPY"] == qty
    env.store.close()


def test_a_rejected_order_is_journalled_and_alerted_and_the_rest_proceed(env):
    broker = RejectingBroker(env.world, {"AAPL"})
    result = close(env, B, broker=broker)
    assert result["status"] == "completed" and result["moc_fallback"] is False
    assert [order_id for order_id, _ in result["rejected"]] == ["bk-20251127-close-AAPL-b"]
    # A refusal that is not about cls is not re-sent and leaves the others on cls.
    assert {key: value[2:4] for key, value in sim_orders(env, B).items()} == {
        "bk-20251127-close-QQQ-s": ("market", "cls"), "bk-20251127-close-SPY-b": ("market", "cls"),
        "bk-20251127-close-XLF-b": ("market", "cls")}
    assert not execution.moc_unsupported(env.store, B)
    assert env.notifier.titles("warning") == ["1 order(s) rejected or unanswered"]
    booked = reconcile(env, B)
    assert booked["opened_lots"] == 3 and booked["mismatches"] == []
    assert {row["status"] for row in env.store.orders(B)} == {"rejected", "filled"}


# --------------------------------------------------------------------------
# Reconciliation breaks and foreign orders
# --------------------------------------------------------------------------

def test_a_position_break_blocks_entries_and_that_symbols_exit_only(env):
    session(env, A)
    session(env, B)
    env.go(C, 10, 0)
    env.world.inject_position("XLF", 209)               # five shares the journal knows nothing of
    result = close(env, C)
    assert result["entries_block_reason"] == "unreconciled_position"
    assert result["blocked_symbols"]["XLF"] == "unreconciled_position"
    made = decisions(env, C)
    assert ("etf_dip_buy", "XLF") not in made            # its exit is withheld
    assert made[("index_weak_close", "QQQ")] == ("skip", 0,
                                                 "entries_blocked:unreconciled_position")
    assert {key for key, value in made.items() if value[0] == "exit"} == {
        ("index_weak_close", "SPY"), ("index_rally_fade", "QQQ"), ("stock_dip_buy", "AAPL")}
    assert not any("XLF" in key for key in sim_orders(env, C))
    assert env.notifier.titles("critical") == ["Positions do not reconcile", "Exit withheld"]
    booked = reconcile(env, C)
    assert env.world.positions == {"XLF": 209}           # untouched: neither traded nor fixed
    assert booked["mismatches"] == [{"symbol": "XLF", "journal_qty": 204, "broker_qty": 209}]
    assert "Positions do not reconcile after the close" in env.notifier.titles("critical")


def test_a_foreign_order_freezes_its_symbol_and_is_never_touched(env):
    session(env, A)
    env.go(B, 10, 0)
    env.world.inject_foreign_order("AAPL", "buy", 3, limit_price=100.0)
    result = close(env, B)
    assert result["blocked_symbols"]["AAPL"] == "foreign_order"
    assert result["entries_block_reason"] == ""
    made = decisions(env, B)
    assert made[("stock_dip_buy", "AAPL")] == ("skip", 0, "symbol_blocked:foreign_order")
    assert made[("etf_dip_buy", "XLF")][0] == "enter_long"
    assert env.world.orders["manual-1"].status == "new"
    assert env.notifier.titles("critical") == ["Foreign open order"]
    reconcile(env, B)
    # A foreign order in a symbol with an exit due: the exit waits for the operator.
    env.go(C, 10, 0)
    env.world.inject_foreign_order("XLF", "sell", 1, client_order_id="manual-2")
    close(env, C)
    assert ("etf_dip_buy", "XLF") not in decisions(env, C)
    assert not any("XLF" in key for key in sim_orders(env, C))
    assert env.world.orders["manual-2"].status == "new"
    assert "Exit withheld" in env.notifier.titles("critical")


# --------------------------------------------------------------------------
# Risk modes
# --------------------------------------------------------------------------

def test_daily_loss_stop_blocks_entries_that_session_and_lapses_the_next(env):
    session(env, A)
    env.go(B, 10, 0)
    env.world.cash -= 2_500.0
    result = close(env, B)
    assert result["risk_mode"] == "daily_loss_stop" and result["entries"] == 0
    assert decisions(env, B)[("etf_dip_buy", "XLF")] == ("skip", 0,
                                                         "entries_blocked:daily_loss_stop")
    assert env.notifier.titles("warning") == ["Risk mode daily_loss_stop"]
    assert read_heartbeat(env.store.heartbeat_path)["status"] == "daily_loss_stop"
    reconcile(env, B)
    result = close(env, C)
    assert result["risk_mode"] == "running" and result["exits"] == 2
    assert decisions(env, C)[("index_weak_close", "QQQ")][2] == "opposite_position"


def test_drawdown_pause_holds_until_acknowledged_and_survives_a_restart(env, tmp_path):
    env.store.record_equity(at(date(2025, 11, 25), 16, 20), date(2025, 11, 25), "close",
                            replace(env.broker.account(), equity=115_000.0), Exposure())
    session(env, A)
    assert risk.current_mode(env.store, A) is RiskMode.DRAWDOWN_PAUSE
    assert "Risk mode drawdown_pause" in env.notifier.titles("critical")
    assert env.store.open_lots() == []                   # no entries on A
    env.store.close()
    env.store = Store(tmp_path / "runtime", clock=lambda: env.world.now)    # restart
    result = close(env, B)
    assert result["risk_mode"] == "drawdown_pause" and result["entries"] == 0
    with pytest.raises(risk.RiskError):
        risk.resume(env.store, today=B)
    risk.resume(env.store, today=B, ack_drawdown=True, equity=env.broker.account().equity)
    assert risk.current_mode(env.store, B) is RiskMode.RUNNING


def test_killed_sends_nothing_and_paused_still_exits(env):
    session(env, A)
    session(env, B)
    risk.kill(env.store, "test")
    result = close(env, C)
    assert result["status"] == "killed"
    assert sim_orders(env, C) == {} and env.store.decisions(C) == []
    assert read_heartbeat(env.store.heartbeat_path)["status"] == "killed"
    # Left killed, the session's exits wait for the next one.
    risk.unkill(env.store)
    reconcile(env, C)
    assert risk.current_mode(env.store, D) is RiskMode.PAUSED
    result = close(env, D)
    assert (result["risk_mode"], result["entries"]) == ("paused", 0)
    assert result["exits"] >= 3 and len(sim_orders(env, D)) == result["orders"]


# --------------------------------------------------------------------------
# Reconcile run
# --------------------------------------------------------------------------

class LateData(SimMarketData):
    """Daily bars that do not show today's session until ``published``."""

    published = False

    def daily_bars(self, symbols, start, end):
        out = super().daily_bars(symbols, start, end)
        if self.published:
            return out
        today = pd.Timestamp(self.world.now.date())
        trimmed = {symbol: frame[frame.index < today] for symbol, frame in out.items()}
        return {symbol: frame for symbol, frame in trimmed.items() if len(frame)}


def test_reconcile_waits_for_the_official_close_then_books_everything(env):
    close(env, B)
    data = LateData(env.world)
    assert reconcile(env, B, 16, 19) == {"status": "not_due", "session_date": B.isoformat()}
    waiting = reconcile(env, B, 16, 20, data=data)
    assert waiting == {"status": "waiting_for_official_close", "session_date": B.isoformat()}
    assert env.store.get_run("reconcile", B) is None and env.store.open_lots() == []
    assert env.store.equity_closes() == []
    data.published = True
    booked = reconcile(env, B, 16, 25, data=data)
    assert (booked["status"], booked["opened_lots"], booked["stand_in_closes"]) == (
        "completed", 4, [])
    again = reconcile(env, B, 16, 30, data=data)
    assert again == {**booked, "already_completed": True}
    assert len(env.store.open_lots()) == 4 and len(env.store.equity_closes()) == 1


def test_booked_symbols_and_the_benchmark_never_take_a_stand_in_close(env):
    # A stand-in would enter the lots, the benchmark series and the per-trade
    # excess for good, so the session waits for its official closes however
    # long that takes, and a later catch-up finishes it.
    close(env, B)
    data = LateData(env.world)
    for hour, minute in ((16, 59), (17, 0), (18, 30)):
        assert reconcile(env, B, hour, minute, data=data)["status"] == \
            "waiting_for_official_close"
    assert env.store.get_run("reconcile", B) is None and env.store.open_lots() == []
    assert B.isoformat() not in (env.store.get_state(runner.BENCHMARK_CLOSES_KEY) or {})
    data.published = True
    booked = runner.run_reconcile(env.go(C, 9, 0), **env.deps(), session_date=B)
    assert booked["status"] == "completed" and booked["stand_in_closes"] == []
    true_close = float(BARS["SPY"]["close"].loc[pd.Timestamp(B)])
    assert env.store.get_state(runner.BENCHMARK_CLOSES_KEY)[B.isoformat()] == true_close
    assert {lot.benchmark_entry_price for lot in env.store.open_lots()} == {true_close}


class HiddenSymbolData(SimMarketData):
    """Daily bars without today's bar of one symbol, and minute bars that
    show a price from after the session."""

    hidden = "QQQ"

    def daily_bars(self, symbols, start, end):
        out = super().daily_bars(symbols, start, end)
        today = pd.Timestamp(self.world.now.date())
        frame = out.get(self.hidden)
        if frame is not None:
            out[self.hidden] = frame[frame.index < today]
        return out

    def session_bars(self, symbols, session, asof):
        return {symbol: replace(bar, last=999.0)
                for symbol, bar in super().session_bars(symbols, session, asof).items()}


def test_only_a_merely_marked_symbol_takes_its_last_daily_close_as_a_stand_in(env):
    session(env, A)                                     # QQQ is held on B but not traded
    close(env, B)
    booked = reconcile(env, B, data=HiddenSymbolData(env.world))
    assert booked["status"] == "completed" and booked["stand_in_closes"] == ["QQQ"]
    assert "No official close" in env.notifier.titles("warning")
    marks = env.store.get_state(runner.BENCHMARK_CLOSES_KEY)
    assert marks[B.isoformat()] == float(BARS["SPY"]["close"].loc[pd.Timestamp(B)])
    packet = json.loads((env.store.runtime_dir / "outbox" / B.isoformat() / "close.json")
                        .read_text())
    qqq = next(lot for lot in packet["open_lots"] if lot["symbol"] == "QQQ")
    assert qqq["last_price"] == float(BARS["QQQ"]["close"].loc[pd.Timestamp(A)])   # never 999


class StickyBroker(SimBroker):
    """Reports every book order as still working until ``released``."""

    def __init__(self, world) -> None:
        super().__init__(world)
        self.released, self.cancelled = False, []

    def get_order(self, client_order_id):
        order = super().get_order(client_order_id)
        if order is None or self.released:
            return order
        return replace(order, status="partially_filled")

    def cancel(self, client_order_id) -> None:
        self.cancelled.append(client_order_id)


@pytest.mark.parametrize("style, minute, cancelled", [("moc", 44, 0), ("limit_near_close", 55, 4)])
def test_orders_still_working_keep_the_session_pending(tmp_path, style, minute, cancelled):
    config = make_config(tmp_path, execution={"style": style})
    env = Env.build(tmp_path, scenario_bars(), config)
    assert close(env, B, 15, minute)["orders"] == 4
    broker = StickyBroker(env.world)
    pending = reconcile(env, B, broker=broker)
    assert pending["status"] == "pending" and len(pending["pending_orders"]) == 4
    packet = env.store.runtime_dir / "outbox" / B.isoformat() / "close.json"
    assert not packet.exists()                           # the analyst reads only the final one
    assert pending["mismatches"] == []                   # the fills are known, just not booked
    assert env.store.get_run("reconcile", B)["status"] == "running"
    assert env.store.open_lots() == []
    # A cls order is final and is never cancelled; a working limit day order is.
    assert len(broker.cancelled) == cancelled
    broker.released = True
    done = reconcile(env, B, 16, 25, broker=broker)
    assert (done["status"], done["opened_lots"]) == ("completed", 4) and packet.exists()
    env.store.close()


def test_an_earlier_session_can_be_reconciled_later_without_touching_equity_or_risk(env):
    session(env, A)
    close(env, B)
    env.go(C, 10, 0)                                     # the next session is already open
    env.world.cash -= 5_000.0                            # would trip the daily stop if evaluated
    booked = runner.run_reconcile(env.world.now, session_date=B, **env.deps())
    assert (booked["status"], booked["opened_lots"], booked["equity"]) == ("completed", 2, None)
    assert [row["session_date"] for row in env.store.equity_closes()] == [A.isoformat()]
    assert risk.current_mode(env.store, C) is RiskMode.RUNNING
    assert {lot.entry_date for lot in env.store.open_lots()} == {A, B}


def test_reconcile_reports_an_order_rejected_after_acceptance(env):
    close(env, B)
    env.world.reject_next("AAPL", "halted", at_close=True)
    booked = reconcile(env, B)
    assert booked["opened_lots"] == 3
    assert "Order rejected after acceptance" in env.notifier.titles("warning")


# --------------------------------------------------------------------------
# Monitor
# --------------------------------------------------------------------------

def stressed(env: Env) -> None:
    """A long and a short stock lot far under water, and an ETF lot likewise."""
    held_lot(env, "AAPL", 10, sleeve="stock_dip_buy", price=env.world.price("AAPL") * 1.2,
             entry_date=A)
    held_lot(env, "JPM", 10, side=Side.SHORT, sleeve="stock_dip_buy",
             price=env.world.price("JPM") / 1.2, entry_date=A)
    held_lot(env, "SPY", 10, price=env.world.price("SPY") * 2, entry_date=A)


def test_monitor_sends_catastrophe_exits_for_long_and_short_stock_lots(env):
    now = env.go(B, 11, 0)
    stressed(env)
    result = runner.run_monitor(now, **env.deps())
    assert result["catastrophe_exits"] == ["bk-20251127-cat-AAPL-s", "bk-20251127-cat-JPM-b"]
    assert sim_orders(env, B) == {
        "bk-20251127-cat-AAPL-s": ("sell", 10, "market", "day", "filled"),
        "bk-20251127-cat-JPM-b": ("buy", 10, "market", "day", "filled")}
    # Booked in the same pass through the settle path; the ETF lot has no such exit.
    assert [lot.symbol for lot in env.store.open_lots()] == ["SPY"]
    assert {lot.exit_reason for lot in env.store.closed_lots()} == {"catastrophe_exit"}
    assert result["mismatches"] == [] and env.world.positions == {"SPY": 10}
    assert env.notifier.titles("critical") == ["Catastrophe exit"]
    beat = read_heartbeat(env.store.heartbeat_path)
    assert (beat["status"], beat["detail"]["cycle"]) == ("ok", "monitor")
    # A later pass has nothing left to do, and the close run starts from a clean book.
    again = runner.run_monitor(env.go(B, 11, 5), **env.deps())
    assert again["catastrophe_exits"] == [] and len(env.world.orders) == 2
    assert close(env, B)["entries_block_reason"] == ""


@pytest.mark.parametrize("hour, minute, killed", [(9, 33, False), (15, 40, False), (11, 0, True)])
def test_no_catastrophe_exit_outside_its_window_or_when_killed(env, hour, minute, killed):
    now = env.go(B, hour, minute)
    stressed(env)
    if killed:
        risk.kill(env.store, "test")
    result = runner.run_monitor(now, **env.deps())
    assert result["catastrophe_exits"] == [] and env.world.orders == {}
    assert len(env.store.open_lots()) == 3


def test_no_second_order_in_a_symbol_that_has_one_working(env):
    now = env.go(B, 11, 0)
    stressed(env)
    env.world.inject_foreign_order("AAPL", "sell", 10, limit_price=500.0)
    result = runner.run_monitor(now, **env.deps())
    assert result["catastrophe_exits"] == ["bk-20251127-cat-JPM-b"]
    assert not any("AAPL" in key for key in sim_orders(env, B))


def test_monitor_outside_the_session_does_nothing(env):
    assert runner.run_monitor(env.go(B, 8, 0), **env.deps()) == {"status": "not_in_session"}
    assert runner.run_monitor(env.go(B, 16, 0), **env.deps()) == {"status": "not_in_session"}
    assert env.store.list_runs() == [] and not env.store.heartbeat_path.exists()


def test_monitor_applies_the_risk_rules_and_records_intraday_equity(env):
    now = env.go(B, 11, 0)
    env.world.cash -= 3_000.0
    result = runner.run_monitor(now, **env.deps())
    assert result["risk_mode"] == "daily_loss_stop"
    assert env.notifier.titles("warning") == ["Risk mode daily_loss_stop"]
    assert read_heartbeat(env.store.heartbeat_path)["status"] == "daily_loss_stop"
    runner.run_monitor(env.go(B, 11, 5), **env.deps())
    assert env.notifier.titles("warning") == ["Risk mode daily_loss_stop"]    # said once
    marks = env.store._rows("SELECT kind, equity FROM equity")
    assert [row["kind"] for row in marks] == ["intraday", "intraday"]
    assert len(env.store.list_runs("monitor")) == 1      # one row per session


def test_monitor_warns_about_breaks_and_possible_corporate_actions(env):
    now = env.go(B, 11, 0)
    held_lot(env, "JPM", 10, sleeve="stock_dip_buy", price=env.world.price("JPM"), entry_date=A)
    env.world.inject_position("XLF", 4)
    env.world.set_drift_bps(-4_000.0, "JPM")            # a 40% gap since yesterday's close
    result = runner.run_monitor(now, **{**env.deps(), "config": replace(
        env.config, risk=replace(env.config.risk, daily_loss_stop_pct=0.2))})
    assert result["mismatches"] == [{"symbol": "XLF", "journal_qty": 0, "broker_qty": 4}]
    warnings = env.notifier.titles("warning")
    assert "JPM moved -40%" in warnings and "Positions do not reconcile" in warnings


class RejectsLater(SimBroker):
    """Reports one accepted order as rejected when it is looked up."""

    def __init__(self, world, order_id: str) -> None:
        super().__init__(world)
        self.order_id = order_id

    def get_order(self, client_order_id):
        order = super().get_order(client_order_id)
        if order is not None and client_order_id == self.order_id:
            return replace(order, status="rejected", reject_reason="not shortable today")
        return order


def test_monitor_finds_orders_rejected_after_acceptance_and_says_so_once(env):
    close(env, A, 15, 30, config=replace(env.config, execution=replace(
        env.config.execution, decision_minutes_before_close=30)))
    broker = RejectsLater(env.world, "bk-20251126-close-QQQ-s")
    first = runner.run_monitor(env.go(A, 15, 35), **{**env.deps(), "broker": broker})
    assert first["rejected"] == ["bk-20251126-close-QQQ-s"]
    second = runner.run_monitor(env.go(A, 15, 40), **{**env.deps(), "broker": broker})
    assert second["rejected"] == []
    assert env.notifier.titles("warning") == ["Order rejected after acceptance"]
    row = next(row for row in env.store.orders(A) if row["symbol"] == "QQQ")
    assert (row["status"], row["reject_reason"]) == ("rejected", "not shortable today")


# --------------------------------------------------------------------------
# The service loop
# --------------------------------------------------------------------------

def run_day(env: Env, day: date, start: tuple[int, int], end: tuple[int, int],
            state: dict | None = None, step: int = 1) -> list[tuple[str, str]]:
    """Drive ``tick`` through a day in ``step``-minute steps; returns (HH:MM, action)."""
    state = {} if state is None else state
    now, stop = at(day, *start), at(day, *end)
    log = []
    while now <= stop:
        env.world.set_time(now)
        log += [(f"{now:%H:%M}", action) for action in runner.tick(now, state, **env.deps())]
        now += timedelta(minutes=step)
    return log


def test_tick_sequences_a_whole_session(env):
    log = run_day(env, B, (9, 0), (17, 30))
    monitors = [stamp for stamp, action in log if action == "monitor:completed"]
    assert monitors[0] == "09:30" and monitors[1] == "09:35" and monitors[-1] == "15:55"
    assert len(monitors) == 78
    assert [item for item in log if item[1].startswith("close")] == [("15:44", "close:completed")]
    assert [item for item in log if item[1].startswith("reconcile")] == [
        ("16:20", "reconcile:completed")]
    beats = [stamp for stamp, action in log if action == "heartbeat"]
    assert beats[:6] == ["09:00", "09:05", "09:10", "09:15", "09:20", "09:25"]
    assert beats[-1] == "17:30" and "16:00" in beats
    assert len(env.store.open_lots()) == 4
    assert env.notifier.titles("critical") == []


def test_tick_retries_the_reconcile_every_five_minutes_and_the_catch_up_finishes_it(env):
    close(env, B)
    data = LateData(env.world)
    env.data = data
    log = run_day(env, B, (16, 10), (17, 20))
    tries = [item for item in log if item[1].startswith("reconcile")]
    assert tries[:3] == [("16:20", "reconcile:waiting_for_official_close"),
                         ("16:25", "reconcile:waiting_for_official_close"),
                         ("16:30", "reconcile:waiting_for_official_close")]
    assert tries[-1] == ("17:00", "reconcile:waiting_for_official_close") and len(tries) == 9
    assert env.notifier.titles("critical") == ["Session not reconciled"]
    log = run_day(env, C, (8, 0), (8, 0))               # the next day's start-up catch-up
    assert ("08:00", "catch_up_reconcile:completed") in log
    assert env.notifier.titles("critical") == ["Session not reconciled"]


def test_tick_gives_up_on_a_session_that_cannot_be_reconciled(env):
    close(env, B)
    env.broker = StickyBroker(env.world)
    log = run_day(env, B, (16, 20), (17, 30))
    tries = [item for item in log if item[1].startswith("reconcile")]
    assert tries[-1] == ("17:00", "reconcile:pending") and len(tries) == 9
    assert env.notifier.titles("critical") == ["Session not reconciled"]


def test_a_late_start_inside_the_window_still_runs_the_close(env):
    log = run_day(env, B, (15, 50), (15, 59))
    assert ("15:50", "close:completed") in log
    assert {order[2:4] for order in sim_orders(env, B).values()} == {("limit", "day")}


def test_a_late_start_after_the_window_alerts_once_and_sends_nothing(env):
    log = run_day(env, B, (15, 57), (16, 30))
    assert [item for item in log if item[1].startswith("close")] == [("15:57", "close:too_late")]
    assert env.world.orders == {}
    assert env.notifier.titles("critical") == ["Missed close run"]
    assert ("16:20", "reconcile:completed") in log       # the day is still marked and packed


def test_a_start_after_the_close_reports_the_missed_run(env):
    log = run_day(env, B, (16, 40), (16, 45))
    assert env.notifier.titles("critical") == ["Missed close run"]
    assert ("16:40", "reconcile:completed") in log


def test_a_restart_catches_up_an_unreconciled_session(env):
    session(env, A)
    close(env, B)                                        # the trader dies before reconciling B
    log = run_day(env, C, (9, 0), (9, 5))
    assert log[0] == ("09:00", "catch_up_reconcile:completed")
    assert env.store.get_run("reconcile", B)["status"] == "completed"
    assert {lot.entry_date for lot in env.store.open_lots()} == {A, B}
    # With the journal caught up, the day's close run trades normally.
    assert close(env, C)["exits"] == 4


def test_a_failing_cycle_is_journalled_and_the_loop_goes_on(env, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("monitor broke")

    monkeypatch.setattr(runner, "run_monitor", boom)
    log = run_day(env, B, (10, 0), (10, 6))
    assert [action for _, action in log] == ["monitor:error", "monitor:error"]
    assert read_heartbeat(env.store.heartbeat_path)["status"] == "error"
    assert env.notifier.titles("critical") == ["monitor cycle failed"] * 2


def test_serve_runs_until_stopped_and_leaves_the_risk_mode_alone(env):
    risk.pause(env.store, "operator")
    stop = threading.Event()
    moments = iter(at(B, 10, minute) for minute in range(0, 59))
    naps = []

    def sleep(seconds: float) -> None:
        naps.append(seconds)
        env.world.set_time(at(B, 10, len(naps)))
        if len(naps) == 3:
            stop.set()

    env.go(B, 10, 0)
    runner.serve(clock=lambda: next(moments), sleep=sleep, stop=stop, step_seconds=7.0,
                 **env.deps())
    assert naps == [7.0, 7.0, 7.0]
    kinds = [row["kind"] for row in env.store.events()]
    assert kinds[1] == "serve_started" and kinds[-1] == "serve_stopped"
    assert risk.current_mode(env.store, B) is RiskMode.PAUSED
    assert read_heartbeat(env.store.heartbeat_path)["status"] == "paused"


# --------------------------------------------------------------------------
# Regressions from the review
# --------------------------------------------------------------------------

def test_a_catastrophe_exit_is_never_sent_in_a_symbol_that_does_not_reconcile(env):
    now = env.go(B, 11, 0)
    stressed(env)
    env.world.inject_position("AAPL", 0)                # sold outside the book
    result = runner.run_monitor(now, **env.deps())
    assert result["catastrophe_exits"] == ["bk-20251127-cat-JPM-b"]
    assert "AAPL" not in env.world.positions and not any("AAPL" in key for key in env.world.orders)
    assert "AAPL" in {lot.symbol for lot in env.store.open_lots()}
    assert "Positions do not reconcile" in env.notifier.titles("warning")


def test_a_persistent_break_is_reported_once_until_it_changes(env):
    for minute in (0, 5, 10):
        runner.run_monitor(env.go(B, 10, minute), **{**env.deps(), "broker": env.broker})
        if minute == 0:
            env.world.inject_position("JPM", 7)
    runner.run_monitor(env.go(B, 10, 15), **env.deps())
    env.world.inject_position("JPM", 9)                 # the break changes: said again
    runner.run_monitor(env.go(B, 10, 20), **env.deps())
    runner.run_monitor(env.go(B, 10, 25), **env.deps())
    assert env.notifier.titles("warning").count("Positions do not reconcile") == 2
    assert [row["kind"] for row in env.store.events(min_level="warning")].count(
        "unreconciled_position") == 2
    runner.run_monitor(env.go(C, 10, 0), **env.deps())   # a reminder the next session
    assert env.notifier.titles("warning").count("Positions do not reconcile") == 3


def failing_close(env: Env, day: date) -> None:
    """The first attempt of the close run journals its plan and then fails."""
    broker = FlakyBroker(env.world, after=False, error=RuntimeError)
    assert close(env, day, broker=broker)["status"] == "failed"
    assert not any(f"{day:%Y%m%d}" in key for key in env.world.orders)


def test_a_resumed_close_run_sends_no_entry_that_the_mode_now_forbids(env):
    session(env, A)
    failing_close(env, B)
    risk.pause(env.store, "operator stops entries after the failure")
    retry = close(env, B, 15, 46)
    assert (retry["status"], retry["entries"], retry["entries_block_reason"]) == (
        "completed", 0, "paused")
    assert sim_orders(env, B) == {}
    assert {row["action"] for row in env.store.decisions(B)} == {"skip"}
    assert decisions(env, B)[("etf_dip_buy", "XLF")] == ("skip", 0, "entries_blocked:paused")
    booked = reconcile(env, B)
    assert (booked["opened_lots"], booked["mismatches"]) == (0, [])


def test_a_resumed_close_run_sends_nothing_in_a_symbol_frozen_since(env):
    session(env, A)
    failing_close(env, B)
    env.world.inject_foreign_order("XLF", "sell", 5, limit_price=999.0)
    retry = close(env, B, 15, 46)
    assert retry["blocked_symbols"]["XLF"] == "foreign_order"
    assert list(sim_orders(env, B)) == ["bk-20251127-close-AAPL-b"]
    assert decisions(env, B)[("etf_dip_buy", "XLF")] == (
        "skip", 0, "symbol_blocked:foreign_order")


def test_a_resumed_run_withholds_an_exit_in_a_symbol_frozen_since(env):
    session(env, A)
    session(env, B)
    failing_close(env, C)
    env.world.inject_foreign_order("XLF", "buy", 5, limit_price=1.0)
    retry = close(env, C, 15, 46)
    assert retry["exits"] == 3 and "bk-20251128-close-XLF-s" not in env.world.orders
    assert "Exit withheld" in env.notifier.titles("critical")
    assert {key.split("-")[3] for key in sim_orders(env, C)} == {"AAPL", "QQQ", "SPY"}


class AccountFlags(SimBroker):
    def __init__(self, world, **flags) -> None:
        super().__init__(world)
        self.flags = flags

    def account(self):
        return replace(super().account(), **self.flags)


def test_an_account_that_cannot_short_gets_no_short_entry(env):
    result = close(env, A, broker=AccountFlags(env.world, shorting_enabled=False))
    assert decisions(env, A)[("index_rally_fade", "QQQ")] == ("skip", 0, "not_shortable")
    assert list(sim_orders(env, A)) == ["bk-20251126-close-SPY-b"] and result["entries"] == 1
    assert env.notifier.titles("warning") == ["Account cannot sell short"]


def test_a_blocked_account_gets_no_order_at_all(env):
    result = close(env, A, broker=AccountFlags(env.world, trading_blocked=True))
    assert result["status"] == "failed" and "trading is blocked" in result["error"]
    assert env.world.orders == {} and env.store.orders(A) == []


def test_a_killed_close_run_can_still_send_the_exits_after_unkill(env):
    session(env, A)
    session(env, B)
    risk.kill(env.store, "test")
    assert close(env, C)["status"] == "killed"
    assert env.store.get_run("close", C)["status"] == "killed"
    assert env.store.get_state(runner.EVALUATION_START_KEY) == A.isoformat()
    risk.unkill(env.store)
    again = close(env, C, 15, 46)
    assert (again["status"], again["exits"], again["entries"]) == ("completed", 4, 0)
    assert len(sim_orders(env, C)) == 4


def test_no_entry_where_a_catastrophe_exit_left_today(env):
    session(env, A)
    lot = held_lot(env, "AAPL", 10, sleeve="stock_dip_buy",
                   price=env.world.price("AAPL") * 1.3, entry_date=A)
    assert runner.run_monitor(env.go(B, 11, 0), **env.deps())["catastrophe_exits"] == [
        "bk-20251127-cat-AAPL-s"]
    assert not env.store.get_lot(lot.lot_id).is_open
    result = close(env, B)
    assert result["blocked_symbols"]["AAPL"] == "catastrophe_exit_today"
    assert decisions(env, B)[("stock_dip_buy", "AAPL")] == (
        "skip", 0, "symbol_blocked:catastrophe_exit_today")


class StaleQuotes(SimMarketData):
    def session_bars(self, symbols, session, asof):
        return {symbol: replace(bar, bid=None, ask=None)
                for symbol, bar in super().session_bars(symbols, session, asof).items()}


def test_missing_quotes_are_alerted_not_only_skipped(env):
    result = close(env, A, data=StaleQuotes(env.world))
    assert result["entries"] == 0 and set(result["blocked_symbols"].values()) == {"no_data"}
    assert env.notifier.titles("critical") == ["Market data missing"]
    assert "5 symbols without data" in env.notifier.sent[-1][2]


class LaggingSymbol(SimMarketData):
    """Daily bars without today's bar for ``lagging`` symbols."""

    lagging = {"AAPL"}

    def daily_bars(self, symbols, start, end):
        today = pd.Timestamp(self.world.now.date())
        return {symbol: frame[frame.index < today] if symbol in self.lagging else frame
                for symbol, frame in super().daily_bars(symbols, start, end).items()}


def test_reconcile_waits_for_every_traded_symbols_official_close(env):
    env.world.set_drift_bps(-40.0, "AAPL")
    close(env, B)
    data = LaggingSymbol(env.world)
    assert reconcile(env, B, data=data)["status"] == "waiting_for_official_close"
    data.lagging = set()
    booked = reconcile(env, B, 16, 25, data=data)
    assert (booked["status"], booked["stand_in_closes"]) == ("completed", [])
    row = next(row for row in env.store.orders(B) if row["symbol"] == "AAPL")
    assert row["official_close"] == pytest.approx(float(BARS["AAPL"]["close"].loc[pd.Timestamp(B)]))


def test_a_catch_up_reconcile_counts_later_unbooked_fills_as_expected(env):
    session(env, A)
    close(env, B)
    reconcile(env, B, 16, 15)                            # not due: B stays unreconciled
    close(env, C)
    log = run_day(env, C, (16, 5), (16, 5))
    assert log[0] == ("16:05", "catch_up_reconcile:completed")
    detail = env.store.get_run("reconcile", B)["detail"]
    assert '"mismatches": []' in detail
    assert "Positions do not reconcile after the close" not in env.notifier.titles("critical")


class ClockFailsOnce(SimBroker):
    failed = False

    def clock(self):
        if not self.failed:
            self.failed = True
            raise runner.BrokerError("timeout talking to the broker")
        return super().clock()


def test_a_broker_clock_failure_at_start_up_does_not_skip_the_catch_up(env):
    close(env, A)                                        # the service dies before reconciling A
    env.broker = ClockFailsOnce(env.world)
    log = run_day(env, B, (9, 0), (9, 0))
    assert log[0] == ("09:00", "catch_up_reconcile:completed")
    assert close(env, B)["entries_block_reason"] == ""


def test_a_restart_alerts_once_for_a_session_missed_entirely(env):
    session(env, A)
    run_day(env, C, (9, 0), (9, 5))                      # down for the whole of B
    assert env.notifier.titles("critical") == ["Missed close run"]
    assert any(B.isoformat() in row["message"] for row in env.store.events(min_level="critical"))
    run_day(env, C, (9, 10), (9, 10), state={})          # another restart: said once only
    run_day(env, D, (9, 0), (9, 0))
    assert env.notifier.titles("critical").count("Missed close run") == 2   # B, then C at D


def test_cycles_hold_the_journal_lock_and_tick_waits_when_it_is_taken(env):
    with runner.trader_lock(env.store.runtime_dir):
        with pytest.raises(runner.LockBusy):
            close(env, A)
        log = run_day(env, A, (15, 44), (15, 44))
    assert ("15:44", "close:busy") in log and env.world.orders == {}
    assert env.notifier.titles("critical") == ["Close run blocked"]     # said at once, once
    assert close(env, A)["status"] == "completed"


def test_provisional_row_carries_the_traded_price_columns_of_research_history():
    stamp = pd.Timestamp("2024-06-07")
    bar = ProvisionalBar("NVDA", stamp.date(), 120.0, 122.0, 119.0, 121.0, 5e6,
                         at(stamp.date(), 15, 44))
    live = pd.DataFrame({"open": [1.0], "high": [1.0], "low": [1.0], "close": [118.0],
                         "volume": [1.0]}, index=pd.DatetimeIndex(["2024-06-06"]))
    row = runner._provisional_row(live, bar, stamp)
    # Broker history: the five bar columns only, exactly as before.
    assert list(row.columns) == ["open", "high", "low", "close", "volume"]
    assert row.iloc[0].tolist() == [120.0, 122.0, 119.0, 121.0, 5e6]
    # Research history (a replay): yesterday's split factor and traded-to-adjusted ratio.
    research = live.assign(raw_close=[1180.0 * 1.01], split_factor=[10.0])
    row = runner._provisional_row(research, bar, stamp)
    assert list(row.columns) == [*live.columns, "raw_close", "split_factor"]
    assert row.iloc[0].tolist() == pytest.approx([120.0, 122.0, 119.0, 121.0, 5e6,
                                                  1210.0 * 1.01, 10.0])
    assert row.index.tolist() == [stamp]


# --------------------------------------------------------------------------
# Regressions from the second review
# --------------------------------------------------------------------------

class DiesOnRetry(SimBroker):
    """The process dies when it sends a ``-r1`` re-send."""

    def submit(self, request):
        if request.client_order_id.endswith("-r1"):
            raise RuntimeError("process killed")
        return super().submit(request)


@pytest.mark.parametrize("change", ["none", "paused", "frozen"])
def test_a_resumed_run_filters_a_fallback_that_never_reached_the_broker(env, change):
    session(env, A)
    env.world.reject_next("XLF", "time_in_force cls is not supported for this account")
    assert close(env, B, broker=DiesOnRetry(env.world))["status"] == "failed"
    if change == "paused":
        risk.pause(env.store, "operator stops entries after the failure")
    elif change == "frozen":
        env.world.inject_foreign_order("XLF", "sell", 5, limit_price=999.0)
    close(env, B, 15, 46)
    sent = [key for key in sim_orders(env, B) if "XLF" in key]
    if change == "none":
        assert sent == ["bk-20251127-close-XLF-b-r1"]
    else:
        assert sent == [] and decisions(env, B)[("etf_dip_buy", "XLF")][0] == "skip"


def test_a_paused_resume_still_sends_an_exit_that_was_netted_with_an_entry(tmp_path):
    env = Env.build(tmp_path, make_bars(SMALL_BARS))
    now = env.go(D2, 15, 44)
    lot = held_lot(env, "SPY", 100, price=101.0)
    plan = plan_of(D2, [leave(lot, 102.0), enter("SPY", 30, 102.0, sleeve="index_weak_close")])
    env.store.start_run("close", D2, config_fingerprint="f", code_version="v")
    with pytest.raises(RuntimeError):
        execution.submit_plan(plan, broker=Dies(env.world), store=env.store, run_id=f"close-{D2}",
                              session=env.world.session(D2), now=now, quotes={},
                              execution_config=env.config.execution, notifier=env.notifier)
    resumed, withheld = runner._recheck_resumed_plan(plan, env.store, env.broker, D2, False,
                                                     "paused", {}, True)
    assert withheld == {} and [(o.side, o.qty) for o in resumed.orders] == [("sell", 100)]
    sent = execution.submit_plan(resumed, broker=env.broker, store=env.store,
                                 run_id=f"close-{D2}", session=env.world.session(D2),
                                 now=env.go(D2, 15, 46), quotes={},
                                 execution_config=env.config.execution, notifier=env.notifier)
    assert sent.order_ids == {"SPY": "bk-20260106-close-SPY-s-r1"}
    assert env.world.orders["bk-20260106-close-SPY-s-r1"].qty == 100
    env.store.close()


def test_an_exit_netted_again_is_withheld_while_the_earlier_order_may_still_arrive(tmp_path):
    env = Env.build(tmp_path, make_bars(SMALL_BARS))
    now = env.go(D2, 15, 44)
    lot = held_lot(env, "SPY", 100, price=101.0)
    plan = plan_of(D2, [leave(lot, 102.0), enter("SPY", 30, 102.0, sleeve="index_weak_close")])
    env.store.start_run("close", D2, config_fingerprint="f", code_version="v")
    execution.submit_plan(plan, broker=Unanswering(env.world), store=env.store,
                          run_id=f"close-{D2}", session=env.world.session(D2), now=now, quotes={},
                          execution_config=env.config.execution, notifier=env.notifier)
    resumed, withheld = runner._recheck_resumed_plan(plan, env.store, env.broker, D2, False,
                                                     "paused", {}, True)
    assert resumed.orders == () and "may still reach the broker" in withheld[lot.lot_id]
    env.store.close()


class LosesXLF(SimBroker):
    """Every submission of an XLF sell goes unanswered until ``healed``."""

    healed = False

    def submit(self, request):
        if request.symbol == "XLF" and request.side == "sell" and not self.healed:
            raise execution.BrokerError("read timed out")
        return super().submit(request)


def test_an_unanswered_exit_keeps_the_close_run_open_and_tick_sends_it_again(env):
    session(env, A)
    session(env, B)
    broker = LosesXLF(env.world)
    state: dict = {}
    env.world.set_time(at(C, 15, 44))
    assert runner.tick(at(C, 15, 44), state, **{**env.deps(), "broker": broker})[-1] == \
        "close:pending"
    assert "Exit not sent" in env.notifier.titles("critical")
    assert env.store.get_run("close", C)["status"] == "pending"
    broker.healed = True
    env.world.set_time(at(C, 15, 45))
    assert "close:completed" in runner.tick(at(C, 15, 45), state,
                                             **{**env.deps(), "broker": broker})
    assert "bk-20251128-close-XLF-s" in env.world.orders
    reconcile(env, C)
    assert not [lot for lot in env.store.open_lots() if lot.symbol == "XLF"]


def test_a_catastrophe_exit_is_sent_where_the_broker_holds_more_than_the_lots(env):
    env.go(B, 10, 0)
    held_lot(env, "AAPL", 10, sleeve="stock_dip_buy", price=env.world.price("AAPL"), entry_date=A)
    env.world.inject_position("AAPL", 11)               # one extra share bought by hand
    runner.run_monitor(env.go(B, 10, 0), **env.deps())
    env.world.set_drift_bps(-2500, "AAPL")
    result = runner.run_monitor(env.go(B, 10, 5), **env.deps())
    assert result["catastrophe_exits"] == ["bk-20251127-cat-AAPL-s"]
    assert env.world.positions == {"AAPL": 1}


def test_a_withheld_catastrophe_exit_is_a_critical_alert_said_once(env):
    env.go(B, 10, 0)
    held_lot(env, "AAPL", 10, sleeve="stock_dip_buy", price=env.world.price("AAPL") * 1.2,
             entry_date=A)
    for minute in range(0, 40, 5):
        env.world.reject_next("AAPL", "trading halted")
        result = runner.run_monitor(env.go(B, 10, minute), **env.deps())
    assert result["catastrophe_exits"] == []
    titles = env.notifier.titles("critical")
    assert titles.count("Catastrophe exit") == 4 and titles.count("Catastrophe exit withheld") == 1


def test_a_catastrophe_exit_behind_a_foreign_order_is_alerted(env):
    env.go(B, 10, 0)
    held_lot(env, "AAPL", 10, sleeve="stock_dip_buy", price=env.world.price("AAPL") * 1.2,
             entry_date=A)
    env.world.inject_foreign_order("AAPL", "buy", 1, limit_price=1.0)
    runner.run_monitor(env.go(B, 10, 0), **env.deps())
    runner.run_monitor(env.go(B, 10, 5), **env.deps())
    assert env.notifier.titles("critical") == ["Catastrophe exit withheld"]


def test_symbols_cut_by_the_order_cap_are_journalled_as_skips(tmp_path):
    env = Env.build(tmp_path, scenario_bars(),
                    make_config(tmp_path, execution={"max_orders_per_run": 1}))
    result = close(env, A)
    assert (result["entries"], result["skips"], result["orders"], result["not_sent"]) == (
        1, 1, 1, ["SPY"])
    assert decisions(env, A)[("index_weak_close", "SPY")] == ("skip", 0, "order_cap")
    env.store.close()


def test_a_monitor_kept_out_by_the_lock_is_alerted(env):
    with runner.trader_lock(env.store.runtime_dir):
        run_day(env, B, (10, 0), (10, 20))
    assert env.notifier.titles("warning") == ["Monitor blocked"]


def test_a_catch_up_kept_out_by_the_lock_is_tried_again(env):
    close(env, B)
    state: dict = {}
    with runner.trader_lock(env.store.runtime_dir):
        assert "catch_up_reconcile:busy" in runner.tick(env.go(C, 9, 31), state, **env.deps())
    assert "catch_up_reconcile:completed" in runner.tick(env.go(C, 9, 36), state, **env.deps())
    assert env.store.get_run("reconcile", B)["status"] == "completed"


class AccountFailsAfterTheClose(SimBroker):
    def account(self):
        if self.world.now.hour >= 16:
            raise RuntimeError("account endpoint down")
        return super().account()


def test_a_failing_reconcile_pages_under_one_key(env, monkeypatch):
    close(env, A)
    keys = []
    monkeypatch.setattr(env.notifier, "send",
                        lambda level, title, body="", *, key=None: keys.append((title, key)))
    broker = AccountFailsAfterTheClose(env.world)
    for minute in (20, 25):
        assert reconcile(env, A, minute=minute, broker=broker)["status"] == "failed"
    assert keys == [("Reconcile run failed", f"reconcile-failed-{A}")] * 2


def test_a_session_missed_entirely_is_known_and_no_return_spans_it(env):
    session(env, A)
    session(env, C)                                     # B: the service was down all day
    assert report.journal_sessions(env.store) == [A.isoformat(), B.isoformat(), C.isoformat()]
    assert report._returns(env.store).empty
    assert report._sessions_without_mark(env.store) == [B.isoformat()]


def test_an_untradable_universe_symbol_is_not_reported_as_missing_data(tmp_path):
    bars = {symbol: frame for symbol, frame in scenario_bars().items() if symbol != "JPM"}
    env = Env.build(tmp_path, bars)
    first, _ = session(env, A)
    assert "Market data missing" not in env.notifier.titles()
    assert "JPM" not in first["blocked_symbols"] and first["status"] == "completed"
    env.store.close()


# --------------------------------------------------------------------------
# Orders whose submission went unanswered
# --------------------------------------------------------------------------

def test_an_unanswered_catastrophe_exit_is_never_sent_twice(env):
    now = env.go(B, 11, 0)
    stressed(env)
    broker = Ghost(env.world)
    broker.symbols = frozenset({"AAPL"})
    first = runner.run_monitor(now, **{**env.deps(), "broker": broker})
    assert "bk-20251127-cat-AAPL-s" in first["catastrophe_exits"]
    row = next(row for row in env.store.orders(B) if row["symbol"] == "AAPL")
    assert (row["status"], row["settled_at"]) == ("intent", None)
    assert "AAPL" in {lot.symbol for lot in env.store.open_lots()}
    second = runner.run_monitor(env.go(B, 11, 5), **{**env.deps(), "broker": broker})
    assert second["catastrophe_exits"] == []
    assert [row["client_order_id"] for row in env.store.orders(B) if row["symbol"] == "AAPL"] \
        == ["bk-20251127-cat-AAPL-s"]
    assert "Catastrophe exit withheld" in env.notifier.titles("critical")
    # The close run trades nothing in the symbol while the order may still arrive.
    summary = close(env, B, broker=broker)
    assert summary["blocked_symbols"]["AAPL"] == "unanswered_order"
    broker.deliver()                                    # it arrives after all
    runner.run_reconcile(env.go(B, 16, 20), **env.deps())
    assert "AAPL" not in {lot.symbol for lot in env.store.open_lots()}
    assert execution.reconcile_positions(env.store, env.broker) == []


def test_a_resumed_order_that_changes_side_waits_for_the_unanswered_one(tmp_path):
    env = Env.build(tmp_path, make_bars(SMALL_BARS))
    now = env.go(D2, 15, 44)
    lot = held_lot(env, "SPY", 100, price=101.0)
    plan = plan_of(D2, [leave(lot, 102.0), enter("SPY", 150, 102.0, sleeve="index_weak_close")])
    env.store.start_run("close", D2, config_fingerprint="f", code_version="v")
    execution.submit_plan(plan, broker=Unanswering(env.world), store=env.store,
                          run_id=f"close-{D2}", session=env.world.session(D2), now=now,
                          quotes={}, execution_config=env.config.execution, notifier=env.notifier)
    # Entries blocked on resume: the exit alone would be a sell, the other side.
    resumed, withheld = runner._recheck_resumed_plan(plan, env.store, env.broker, D2, False,
                                                     "paused", {}, True)
    assert resumed.orders == ()
    assert withheld == {lot.lot_id: "the earlier order bk-20260106-close-SPY-b for other shares "
                                    "may still reach the broker"}
    env.store.close()


def test_a_pending_close_run_sends_its_summary_once(env):
    session(env, A)
    session(env, B)
    broker = Ghost(env.world)
    broker.symbols = frozenset({"XLF"})
    env.notifier.sent.clear()
    statuses = [close(env, C, 15, minute, broker=broker)["status"] for minute in (44, 45)]
    assert statuses == ["pending", "pending"]
    assert f"Close run {C}" not in env.notifier.titles()
    assert env.notifier.titles("critical").count("Exit not sent") == 1
    broker.deliver()
    assert close(env, C, 15, 46, broker=broker)["status"] == "completed"
    assert env.notifier.titles().count(f"Close run {C}") == 1
