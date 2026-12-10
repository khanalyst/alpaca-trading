"""Execution tests: order ids, the cls window, submission, settlement and
reconciliation, all against the simulator.

The helpers at the top (``make_bars``, ``make_config``, ``Env``, ``Recorder``)
are shared by the other runner test files.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pandas as pd
import pytest

from book import execution
from book.alpaca import BrokerRejected, BrokerUnavailable, NotSent
from book.config import Config, ExecutionConfig, from_mapping
from book.models import (NEW_YORK, Action, BookPlan, BrokerOrder, Decision, Exposure, Group,
                         Instrument, Lot, OrderIntent, Quote, SessionDay, Side)
from book.sim import SimBroker, SimMarketData, SimWorld
from book.store import Store

# --------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------


class Recorder:
    """A notifier that keeps what it was asked to send."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def send(self, level: str, title: str, body: str = "", *, key: str | None = None) -> bool:
        self.sent.append((level, title, body))
        return True

    def titles(self, level: str | None = None) -> list[str]:
        return [title for lvl, title, _ in self.sent if level is None or lvl == level]


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), NEW_YORK)


def make_bars(closes: Mapping[str, list[float]], start: date = date(2026, 1, 5)) -> dict:
    """Daily bars from closes per symbol on consecutive business days.  Each
    bar opens at the previous close and spans 1% either side of its range."""
    out = {}
    for symbol, values in closes.items():
        index = pd.bdate_range(start, periods=len(values))
        close = np.asarray(values, dtype=float)
        opened = np.concatenate([[close[0]], close[:-1]])
        out[symbol] = pd.DataFrame(
            {"open": opened, "high": np.maximum(opened, close) * 1.01,
             "low": np.minimum(opened, close) * 0.99, "close": close, "volume": 5e6},
            index=index, dtype=float)
    return out


def random_bars(symbols: list[str], sessions: int = 420, seed: int = 11,
                start: date = date(2024, 1, 2)) -> dict:
    """Random-walk bars with enough range and reversals to trigger every rule."""
    rng = np.random.default_rng(seed)
    index = pd.bdate_range(start, periods=sessions)
    out = {}
    for number, symbol in enumerate(symbols):
        returns = rng.normal(0.0006, 0.013, sessions)
        close = (60.0 + 25.0 * number) * np.exp(np.cumsum(returns))
        opened = np.concatenate([[close[0]], close[:-1]]) * (1 + rng.normal(0, 0.003, sessions))
        spread = np.abs(rng.normal(0.006, 0.003, sessions)) + 0.001
        high = np.maximum(opened, close) * (1 + spread * rng.uniform(0, 1, sessions))
        low = np.minimum(opened, close) * (1 - spread * rng.uniform(0, 1, sessions))
        out[symbol] = pd.DataFrame({"open": opened, "high": high, "low": low, "close": close,
                                    "volume": 2e7}, index=index, dtype=float)
    return out


def scenario_bars(sessions: int = 236, start: date = date(2025, 1, 6)) -> dict:
    """Five symbols on steady trends whose last four sessions (A, B, C, D)
    trigger the rules in a known order:

    A: SPY closes weak (index_weak_close buys), QQQ pops in a downtrend
       (index_rally_fade sells short).
    B: XLF and AAPL are oversold in an uptrend (etf_dip_buy, stock_dip_buy);
       the SPY dip buy is refused by the per-symbol cap.
    C: everything exits; a weak-close entry in QQQ is refused (opposite position).
    D: nothing happens.
    """
    index = pd.bdate_range(start, periods=sessions)
    dip, pop = [-0.015, -0.015, 0.03, 0.01], [0.015, 0.015, -0.03, -0.01]
    spec = {"SPY": (100.0, 0.001, dip), "QQQ": (300.0, -0.001, pop), "XLF": (40.0, 0.001, dip),
            "AAPL": (150.0, 0.001, dip), "JPM": (200.0, 0.0, [0.001, -0.001, 0.001, -0.001])}
    out = {}
    for symbol, (first, drift, tail) in spec.items():
        body = [drift + (0.002 if i % 2 else -0.002) for i in range(sessions - len(tail))]
        close = first * np.cumprod(1 + np.array(body + tail))
        opened = np.concatenate([[first], close[:-1]])
        out[symbol] = pd.DataFrame(
            {"open": opened, "high": np.maximum(opened, close) * 1.004,
             "low": np.minimum(opened, close) * 0.996, "close": close, "volume": 5e6},
            index=index, dtype=float)
    return out


def scenario_days(bars: Mapping[str, pd.DataFrame]) -> list[date]:
    """The sessions A, B, C and D of ``scenario_bars``."""
    return [stamp.date() for stamp in bars["SPY"].index[-4:]]


SLEEVES = [
    {"name": "etf_dip_buy", "kind": "dip_buy", "side": "long",
     "groups": ["index_etf", "sector_etf"], "priority": 10,
     "params": {"rsi_period": 2, "rsi_below": 10, "trend_sma": 200, "exit_sma": 5,
                "max_hold_days": 10}},
    {"name": "index_weak_close", "kind": "weak_close", "side": "long", "groups": ["index_etf"],
     "priority": 20, "params": {"ibs_below": 0.2, "max_hold_days": 1}},
    {"name": "index_rally_fade", "kind": "rally_fade", "side": "short", "groups": ["index_etf"],
     "status": "probationary", "size_multiplier": 0.25, "priority": 30,
     "params": {"rsi_period": 2, "rsi_above": 90, "trend_sma": 200, "exit_sma": 5,
                "max_hold_days": 10}},
    {"name": "stock_dip_buy", "kind": "dip_buy", "side": "long", "groups": ["stock"],
     "status": "probationary", "size_multiplier": 0.25, "priority": 40,
     "params": {"rsi_period": 2, "rsi_below": 10, "trend_sma": 200, "exit_sma": 5,
                "max_hold_days": 10}},
]


def make_config(tmp_path: Path, **sections: Any) -> Config:
    """A small universe with the repository's sleeve rules.  Keyword
    arguments replace whole top-level sections of the mapping."""
    raw: dict[str, Any] = {
        "universe": {"index_etfs": ["SPY", "QQQ"], "sector_etfs": {"XLF": "Financials"},
                     "stocks": {"AAPL": "Information Technology", "JPM": "Financials"},
                     "filters": {"min_history_bars": 210}},
        "sleeves": SLEEVES,
        "data": {"history_bars": 260},
        "paths": {"runtime_dir": str(tmp_path / "runtime")},
    }
    raw.update(sections)
    return from_mapping(raw, base=tmp_path)


@dataclass
class Env:
    """A simulated world with a journal, wired the way the runner expects."""

    world: SimWorld
    broker: SimBroker
    data: SimMarketData
    store: Store
    notifier: Recorder
    config: Config

    @classmethod
    def build(cls, tmp_path: Path, bars: Mapping[str, pd.DataFrame], config: Config | None = None,
              **world_options: Any) -> "Env":
        world = SimWorld(bars, **world_options)
        config = config or make_config(tmp_path)
        store = Store(tmp_path / "runtime", clock=lambda: world.now)
        return cls(world, SimBroker(world), SimMarketData(world), store, Recorder(), config)

    def deps(self) -> dict[str, Any]:
        return {"broker": self.broker, "data": self.data, "store": self.store,
                "notifier": self.notifier, "config": self.config}

    def go(self, day: date, hour: int, minute: int = 0) -> datetime:
        now = at(day, hour, minute)
        self.world.set_time(now)
        return now


# --------------------------------------------------------------------------
# Fixtures for this file
# --------------------------------------------------------------------------

D1, D2, D3 = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)
BARS = {"SPY": [100.0, 102.0, 101.0], "QQQ": [50.0, 51.0, 52.0], "XLF": [40.0, 41.0, 39.0],
        "AAPL": [200.0, 190.0, 195.0]}
EXEC = ExecutionConfig()


@pytest.fixture
def env(tmp_path) -> Env:
    built = Env.build(tmp_path, make_bars(BARS))
    yield built
    built.store.close()


def enter(symbol: str, qty: int, price: float, side: Side = Side.LONG,
          sleeve: str = "etf_dip_buy") -> Decision:
    action = Action.ENTER_LONG if side is Side.LONG else Action.ENTER_SHORT
    return Decision(sleeve, symbol, action, side, qty, price, "test_entry")


def leave(lot: Lot, price: float) -> Decision:
    return Decision(lot.sleeve, lot.symbol, Action.EXIT, lot.side, lot.qty, price, "test_exit",
                    lot_id=lot.lot_id)


def plan_of(day: date, *groups: list[Decision]) -> BookPlan:
    """A plan with one net order per group of decisions (one symbol each)."""
    orders, decisions = [], []
    for parts in groups:
        decisions.extend(parts)
        net = sum(-part.side.sign * part.qty if part.action is Action.EXIT
                  else part.side.sign * part.qty for part in parts)
        if net:
            orders.append(OrderIntent(parts[0].symbol, "buy" if net > 0 else "sell", abs(net),
                                      parts[0].ref_price, tuple(parts)))
    return BookPlan(day, tuple(decisions), tuple(orders), Exposure(), Exposure())


def submit(env: Env, plan: BookPlan, now: datetime, *, broker: Any = None,
           config: ExecutionConfig = EXEC) -> execution.SubmitResult:
    env.store.start_run("close", plan.session_date, config_fingerprint="f", code_version="v")
    quotes = env.data.latest_quotes(["SPY", "QQQ", "XLF", "AAPL"])
    result = execution.submit_plan(
        plan, broker=broker or env.broker, store=env.store, run_id=f"close-{plan.session_date}",
        session=env.world.session(plan.session_date), now=now, quotes=quotes,
        execution_config=config, notifier=env.notifier)
    env.store.record_decisions(f"close-{plan.session_date}", plan.session_date, plan.decisions,
                               quotes, result.order_ids)
    return result


def settle(env: Env, day: date, now: datetime, **options: Any) -> execution.SettleResult:
    closes = {symbol: float(frame["close"].loc[pd.Timestamp(day)])
              for symbol, frame in env.world.bars.items()}
    return execution.settle(day, broker=env.broker, store=env.store, official_closes=closes,
                            benchmark_symbol="SPY", now=now, **options)


def held_lot(env: Env, symbol: str, qty: int, side: Side = Side.LONG,
             sleeve: str = "etf_dip_buy", price: float = 100.0,
             entry_date: date = date(2026, 1, 2)) -> Lot:
    """Put a lot in the journal and the matching position at the broker."""
    lot = Lot(f"lot-{sleeve}-{symbol}", sleeve, symbol, side, qty, entry_date, price,
              benchmark_entry_price=99.0)
    env.store.open_lot(lot)
    env.world.inject_position(symbol, env.world.positions.get(symbol, 0) + lot.signed_qty)
    return lot


# --------------------------------------------------------------------------
# Ids, the cls window, limit prices
# --------------------------------------------------------------------------

def test_client_order_ids_are_deterministic_and_short():
    assert execution.client_order_id(D1, "close", "SPY", "buy") == "bk-20260105-close-SPY-b"
    assert execution.client_order_id(D1, "close", "SPY", "sell", 1) == "bk-20260105-close-SPY-s-r1"
    assert execution.client_order_id(D1, "cat", "BRK.B", "sell") == "bk-20260105-cat-BRK_B-s"
    assert len(execution.client_order_id(D1, "close", "ABCDEFGH", "sell", 3)) <= 48
    assert execution.order_kind("bk-20260105-flat-SPY-s-r2") == "flat"
    assert execution.order_kind("manual-1") == ""


def test_cls_window_runs_from_the_open_to_the_cutoff_before_the_calendar_close():
    normal = SessionDay(D1, at(D1, 9, 30), at(D1, 16))
    early = SessionDay(D2, at(D2, 9, 30), at(D2, 13))
    inside = [(normal, at(D1, 9, 30)), (normal, at(D1, 15, 48)), (early, at(D2, 12, 48))]
    outside = [(normal, at(D1, 9, 29)), (normal, at(D1, 15, 49)), (normal, at(D1, 15, 55)),
               (normal, at(D1, 16)), (normal, at(D1, 19, 5)), (normal, at(D1, 23, 59)),
               (early, at(D2, 12, 49)), (early, at(D2, 15, 44)),
               (normal, at(D1, 15, 44) - timedelta(days=1))]
    assert all(execution.in_cls_window(now, session, EXEC) for session, now in inside)
    assert not any(execution.in_cls_window(now, session, EXEC) for session, now in outside)


def test_marketable_limit_crosses_the_quote_and_rounds_passively():
    stamp = at(D1, 15, 50)
    quote = Quote("X", 99.98, 100.02, stamp)
    assert execution.marketable_limit("buy", quote, 100.0, 5) == 100.07    # 100.07001 down
    assert execution.marketable_limit("sell", quote, 100.0, 5) == 99.94    # 99.93001 up
    tight = Quote("X", 10.003, 10.004, stamp)
    assert execution.marketable_limit("buy", tight, 10.0, 1) == 10.01      # 10.00 would not cross
    assert execution.marketable_limit("sell", tight, 10.0, 1) == 10.00
    # No usable quote: the reference price with twice the offset.
    assert execution.marketable_limit("buy", None, 100.0, 5) == 100.10
    assert execution.marketable_limit("sell", Quote("X", 0.0, 0.0, stamp), 100.0, 5) == 99.90


# --------------------------------------------------------------------------
# Submission
# --------------------------------------------------------------------------

def test_cls_orders_inside_the_window_with_exits_first(env):
    now = env.go(D1, 15, 44)
    lot = held_lot(env, "XLF", 30)
    plan = plan_of(D1, [enter("AAPL", 5, 200.0, sleeve="stock_dip_buy")],
                   [enter("QQQ", 10, 50.0)], [leave(lot, 40.0)])
    result = submit(env, plan, now)
    sent = list(env.world.orders.values())
    assert [(o.symbol, o.side, o.qty, o.type, o.time_in_force) for o in sent] == [
        ("XLF", "sell", 30, "market", "cls"), ("AAPL", "buy", 5, "market", "cls"),
        ("QQQ", "buy", 10, "market", "cls")]
    assert result.order_ids == {"XLF": "bk-20260105-close-XLF-s",
                                "AAPL": "bk-20260105-close-AAPL-b",
                                "QQQ": "bk-20260105-close-QQQ-b"}
    assert len(result.accepted) == 3 and not result.rejected and not result.moc_fallback
    rows = env.store.orders(D1)
    assert {row["status"] for row in rows} == {"accepted"}
    assert rows[0]["bid"] is not None and rows[0]["ref_price"] == 40.0
    assert env.notifier.sent == []


@pytest.mark.parametrize("hour, minute", [(15, 49), (15, 55)])
def test_after_the_cutoff_orders_are_marketable_limits_never_cls(env, hour, minute):
    now = env.go(D1, hour, minute)
    submit(env, plan_of(D1, [enter("QQQ", 10, 50.0)]), now)
    order = env.world.orders["bk-20260105-close-QQQ-b"]
    assert (order.type, order.time_in_force) == ("limit", "day")
    assert order.limit_price == execution.marketable_limit(
        "buy", env.data.latest_quotes(["QQQ"])["QQQ"], 50.0, EXEC.limit_offset_bps)


def test_limit_near_close_style_never_builds_cls(env):
    now = env.go(D1, 15, 44)
    submit(env, plan_of(D1, [enter("QQQ", 10, 50.0)]), now,
           config=replace(EXEC, style="limit_near_close"))
    assert [o.time_in_force for o in env.world.orders.values()] == ["day"]


@pytest.mark.parametrize("hour", [9, 16, 19, 23])
def test_nothing_is_sent_outside_the_session(env, hour):
    now = env.go(D1, hour, 5)
    with pytest.raises(execution.ExecutionError):
        submit(env, plan_of(D1, [enter("QQQ", 10, 50.0)]), now)
    assert env.world.orders == {} and env.store.orders(D1) == []


def test_cls_rejection_falls_back_to_a_limit_and_flags_the_session(env):
    now = env.go(D1, 15, 44)
    env.world.reject_next("AAPL", "cls orders are not enabled for this account")
    result = submit(env, plan_of(D1, [enter("AAPL", 5, 200.0, sleeve="stock_dip_buy")],
                                 [enter("QQQ", 10, 50.0)]), now)
    assert result.moc_fallback and result.order_ids["AAPL"] == "bk-20260105-close-AAPL-b-r1"
    assert result.rejected == ()                 # a fallback, not a rejection
    retry = env.world.orders["bk-20260105-close-AAPL-b-r1"]
    assert (retry.type, retry.time_in_force, retry.qty) == ("limit", "day", 5)
    # The rest of the session goes straight to limit orders, under the base id.
    later = env.world.orders["bk-20260105-close-QQQ-b"]
    assert (later.type, later.time_in_force) == ("limit", "day")
    assert execution.moc_unsupported(env.store, D1) and not execution.moc_unsupported(env.store, D2)
    rows = {row["client_order_id"]: row for row in env.store.orders(D1)}
    retired = rows["bk-20260105-close-AAPL-b"]
    assert retired["status"] == "rejected" and retired["settled_at"] is not None
    assert env.notifier.titles("warning") == ["Market-on-close order refused"]
    # Settlement books the entry once, through the replacement order.
    done = settle(env, D1, env.go(D1, 16, 20))
    assert [(lot.symbol, lot.qty) for lot in done.opened] == [("AAPL", 5), ("QQQ", 10)]
    assert execution.reconcile_positions(env.store, env.broker) == []


class RejectingBroker(SimBroker):
    """Refuses every order in the given symbols, the way a hard broker rule would."""

    def __init__(self, world: SimWorld, symbols: set[str]) -> None:
        super().__init__(world)
        self.symbols = symbols

    def submit(self, request):
        if request.symbol in self.symbols:
            raise BrokerRejected("insufficient buying power")
        return super().submit(request)


def test_a_rejected_order_is_journalled_and_alerted_while_the_others_proceed(env):
    now = env.go(D1, 15, 52)
    broker = RejectingBroker(env.world, {"AAPL"})
    result = submit(env, plan_of(D1, [enter("AAPL", 5, 200.0, sleeve="stock_dip_buy")],
                                 [enter("QQQ", 10, 50.0)], [enter("SPY", 3, 100.0)]), now,
                    broker=broker)
    assert result.rejected == (("bk-20260105-close-AAPL-b", "insufficient buying power"),)
    assert sorted(env.world.orders) == ["bk-20260105-close-QQQ-b", "bk-20260105-close-SPY-b"]
    row = env.store.orders(D1)[0]
    assert (row["status"], row["reject_reason"]) == ("rejected", "insufficient buying power")
    assert [e["kind"] for e in env.store.events(min_level="warning")] == ["order_rejected"]
    assert env.notifier.titles("warning") == ["1 order(s) rejected or unanswered"]
    done = settle(env, D1, env.go(D1, 16, 20))
    assert sorted(lot.symbol for lot in done.opened) == ["QQQ", "SPY"]
    assert all(row["settled_at"] for row in env.store.orders(D1))


def test_max_orders_per_run_is_a_hard_stop_that_keeps_the_exits(env):
    now = env.go(D1, 15, 44)
    lot = held_lot(env, "XLF", 30)
    plan = plan_of(D1, [enter("AAPL", 5, 200.0, sleeve="stock_dip_buy")],
                   [enter("QQQ", 10, 50.0)], [leave(lot, 40.0)])
    result = submit(env, plan, now, config=replace(EXEC, max_orders_per_run=2))
    assert result.not_sent == ("QQQ",) and "QQQ" not in result.order_ids
    assert sorted(o.symbol for o in env.world.orders.values()) == ["AAPL", "XLF"]
    assert env.notifier.titles("critical") == ["Order cap reached"]
    # The unsent entry is not mistaken for an internal cross at settlement.
    done = settle(env, D1, env.go(D1, 16, 20))
    assert [lot.symbol for lot in done.opened] == ["AAPL"] and not done.problems


class FlakyBroker(SimBroker):
    """Fails once around ``submit``: before the order is sent, or just after."""

    def __init__(self, world: SimWorld, *, after: bool, error: type[Exception]) -> None:
        super().__init__(world)
        self.after, self.error, self.armed, self.submissions = after, error, True, 0

    def submit(self, request):
        if self.armed and not self.after:
            self.armed = False
            raise self.error("connection lost")
        known = request.client_order_id in self.world.orders
        order = super().submit(request)
        self.submissions += 0 if known else 1
        if self.armed:
            self.armed = False
            raise self.error("connection lost")
        return order


@pytest.mark.parametrize("after", [False, True])
def test_a_crash_around_submit_never_duplicates_an_order(env, after):
    now = env.go(D1, 15, 44)
    broker = FlakyBroker(env.world, after=after, error=RuntimeError)
    plan = plan_of(D1, [enter("QQQ", 10, 50.0)], [enter("SPY", 3, 100.0)])
    with pytest.raises(RuntimeError):
        submit(env, plan, now, broker=broker)
    assert env.store.orders(D1)[0]["status"] == "intent"        # journalled before sending
    result = submit(env, plan, env.go(D1, 15, 45), broker=broker)
    assert broker.submissions == 2 and len(env.world.orders) == 2
    assert sorted(result.accepted) == ["bk-20260105-close-QQQ-b", "bk-20260105-close-SPY-b"]
    assert {row["status"] for row in env.store.orders(D1)} == {"accepted"}
    # A third pass changes nothing.
    submit(env, plan, env.go(D1, 15, 46), broker=broker)
    assert broker.submissions == 2


def test_an_unsent_cls_intent_resumed_after_the_cutoff_becomes_a_limit_order(env):
    now = env.go(D1, 15, 44)
    broker = FlakyBroker(env.world, after=False, error=RuntimeError)
    plan = plan_of(D1, [enter("QQQ", 10, 50.0)])
    with pytest.raises(RuntimeError):
        submit(env, plan, now, broker=broker)
    result = submit(env, plan, env.go(D1, 15, 52), broker=broker)
    assert result.order_ids == {"QQQ": "bk-20260105-close-QQQ-b-r1"} and result.moc_fallback
    assert [(o.type, o.time_in_force) for o in env.world.orders.values()] == [("limit", "day")]
    rows = {row["client_order_id"]: row for row in env.store.orders(D1)}
    assert rows["bk-20260105-close-QQQ-b"]["status"] == "canceled"
    assert not execution.moc_unsupported(env.store, D1)         # the account refused nothing


class Unanswering(SimBroker):
    """Never answers a submission, and never places the order."""

    def submit(self, request):
        raise BrokerUnavailable("no answer")


def test_an_unanswered_submission_stays_an_intent_and_is_resolved_at_settlement(env):
    now = env.go(D1, 15, 44)
    result = submit(env, plan_of(D1, [enter("QQQ", 10, 50.0)]), now, broker=Unanswering(env.world))
    assert result.unknown == ("bk-20260105-close-QQQ-b",)
    assert env.store.orders(D1)[0]["status"] == "intent"
    done = settle(env, D1, env.go(D1, 16, 20))
    row = env.store.orders(D1)[0]
    assert (row["status"], row["reject_reason"]) == ("canceled", "never reached the broker")
    assert done.settled == ("bk-20260105-close-QQQ-b",) and not done.opened


# --------------------------------------------------------------------------
# Settlement
# --------------------------------------------------------------------------

def test_settlement_opens_and_closes_lots_and_is_idempotent(env):
    now = env.go(D1, 15, 44)
    lot = held_lot(env, "XLF", 30, price=38.0)
    submit(env, plan_of(D1, [enter("QQQ", 10, 50.0)], [leave(lot, 40.0)]), now)
    early = settle(env, D1, env.go(D1, 15, 50))
    assert len(early.pending) == 2 and not early.settled and not early.opened
    done = settle(env, D1, env.go(D1, 16, 20))
    assert len(done.settled) == 2 and not done.pending and not done.unfilled_exits
    opened, closed = done.opened[0], done.closed[0]
    assert (opened.lot_id, opened.sleeve, opened.symbol, opened.side, opened.qty,
            opened.entry_date, opened.entry_price, opened.benchmark_entry_price) == (
        "20260105-etf_dip_buy-QQQ", "etf_dip_buy", "QQQ", Side.LONG, 10, D1, 50.0, 100.0)
    assert (closed.lot_id, closed.exit_date, closed.exit_price, closed.exit_reason,
            closed.benchmark_exit_price) == (lot.lot_id, D1, 40.0, "test_exit", 100.0)
    rows = env.store.orders(D1)
    assert all(row["settled_at"] and row["status"] == "filled" for row in rows)
    assert {row["symbol"]: row["official_close"] for row in rows} == {"XLF": 40.0, "QQQ": 50.0}
    again = settle(env, D1, env.go(D1, 16, 25))
    assert again == execution.SettleResult((), (), (), (), (), (), ())
    assert len(env.store.open_lots()) == 1 and len(env.store.closed_lots()) == 1
    assert execution.reconcile_positions(env.store, env.broker) == []


def test_partial_fills_on_entry_and_exit_are_booked_from_filled_qty(env):
    now = env.go(D1, 15, 44)
    lot = held_lot(env, "XLF", 30, price=38.0)
    env.world.partial_fill_next("QQQ", 0.4)
    env.world.partial_fill_next("XLF", 0.5)
    submit(env, plan_of(D1, [enter("QQQ", 10, 50.0)], [leave(lot, 40.0)]), now)
    done = settle(env, D1, env.go(D1, 16, 20))
    assert [(item.symbol, item.qty) for item in done.opened] == [("QQQ", 4)]
    assert [(item.lot_id, item.qty) for item in done.closed] == [(f"{lot.lot_id}.p1", 15)]
    assert done.unfilled_exits == (("XLF", lot.lot_id, 15),)
    assert env.store.get_lot(lot.lot_id).qty == 15 and env.store.get_lot(lot.lot_id).is_open
    assert {row["symbol"]: (row["status"], row["filled_qty"]) for row in env.store.orders(D1)} == {
        "XLF": ("expired", 15), "QQQ": ("expired", 4)}
    assert execution.reconcile_positions(env.store, env.broker) == []


def test_an_expired_unfilled_exit_leaves_the_lot_open(env):
    now = env.go(D1, 15, 44)
    lot = held_lot(env, "XLF", 30)
    env.world.partial_fill_next("XLF", 0.0)
    submit(env, plan_of(D1, [leave(lot, 40.0)]), now)
    done = settle(env, D1, env.go(D1, 16, 20))
    assert done.unfilled_exits == (("XLF", lot.lot_id, 30),) and not done.closed
    assert env.store.get_lot(lot.lot_id).is_open
    assert execution.reconcile_positions(env.store, env.broker) == []


def test_exit_and_entry_in_one_symbol_cross_at_the_official_close(env):
    now = env.go(D1, 15, 44)
    env.world.set_drift_bps(-50.0, "SPY")              # decision price 99.50, official close 100
    lot = held_lot(env, "SPY", 100, price=95.0)
    parts = [leave(lot, 99.5), enter("SPY", 30, 99.5, sleeve="index_weak_close")]
    result = submit(env, plan_of(D1, parts), now)
    order = env.world.orders[result.order_ids["SPY"]]
    assert (order.side, order.qty) == ("sell", 70)
    env.world.partial_fill_next("SPY", 0.5)
    done = settle(env, D1, env.go(D1, 16, 20))
    # 30 shares change hands between the sleeves at the close; 35 of the other 70 were sold.
    assert [(item.sleeve, item.qty, item.entry_price) for item in done.opened] == [
        ("index_weak_close", 30, 100.0)]
    assert [(item.qty, item.exit_price) for item in done.closed] == [(65, 100.0)]
    assert done.unfilled_exits == (("SPY", lot.lot_id, 35),)
    assert env.store.net_positions() == {"SPY": 65}
    assert execution.reconcile_positions(env.store, env.broker) == []


def test_a_zero_net_cross_needs_no_order_and_is_booked_once(env):
    now = env.go(D1, 15, 44)
    lot = held_lot(env, "SPY", 40, price=95.0)
    parts = [leave(lot, 100.0), enter("SPY", 40, 100.0, sleeve="index_weak_close")]
    result = submit(env, plan_of(D1, parts), now)
    assert result.order_ids == {} and env.world.orders == {}
    partial = settle(env, D1, env.go(D1, 15, 50), only_kinds=execution.INTRADAY_KINDS)
    assert not partial.opened                          # intraday passes leave crosses alone
    done = settle(env, D1, env.go(D1, 16, 20))
    assert [(item.sleeve, item.qty, item.entry_price) for item in done.opened] == [
        ("index_weak_close", 40, 100.0)]
    assert [(item.sleeve, item.exit_price) for item in done.closed] == [("etf_dip_buy", 100.0)]
    again = settle(env, D1, env.go(D1, 16, 25))
    assert not again.opened and not again.closed
    assert env.store.net_positions() == {"SPY": 40}


def test_intraday_exits_fill_at_once_and_settle_with_stand_in_prices(env):
    now = env.go(D2, 11, 0)
    env.store.start_run("monitor", D2, config_fingerprint="f", code_version="v")
    long_lot = held_lot(env, "AAPL", 10, sleeve="stock_dip_buy", price=230.0)
    short_lot = held_lot(env, "XLF", 20, side=Side.SHORT, price=35.0)
    sent = execution.submit_exits(
        [long_lot, short_lot], kind="cat", reason="catastrophe_exit", broker=env.broker,
        store=env.store, run_id="monitor-2026-01-06", session=env.world.session(D2), now=now,
        prices={"AAPL": 190.0, "XLF": 41.0})
    assert [(order_id, status) for order_id, status, _ in sent] == [
        ("bk-20260106-cat-AAPL-s", "filled"), ("bk-20260106-cat-XLF-b", "filled")]
    done = execution.settle(D2, broker=env.broker, store=env.store,
                            official_closes={"SPY": 101.5}, benchmark_symbol="SPY", now=now,
                            only_kinds=execution.INTRADAY_KINDS)
    assert [(item.symbol, item.exit_reason, item.benchmark_exit_price) for item in done.closed] == [
        ("AAPL", "catastrophe_exit", 101.5), ("XLF", "catastrophe_exit", 101.5)]
    assert done.closed[0].exit_price == pytest.approx(190.0 * (1 - 1e-4))     # sold at the bid
    assert env.store.open_lots() == [] and env.world.positions == {}
    # A second request the same session gets its own id; the cap stops a runaway loop.
    lot = held_lot(env, "AAPL", 10, sleeve="stock_dip_buy", price=230.0)
    ids = []
    for _ in range(4):
        env.world.inject_position("AAPL", 10)
        ids += execution.submit_exits([lot], kind="cat", reason="catastrophe_exit",
                                      broker=env.broker, store=env.store,
                                      run_id="monitor-2026-01-06",
                                      session=env.world.session(D2), now=now, prices={})
    assert [item[0][-3:] for item in ids] == ["-r1", "-r2", "-r3", "-r3"]
    assert ids[-1][1] == "not_sent"


# --------------------------------------------------------------------------
# Reconciliation
# --------------------------------------------------------------------------

def test_reconciliation_reports_both_directions_and_symbols_outside_the_universe(env):
    env.go(D1, 10, 0)
    held_lot(env, "SPY", 10)
    held_lot(env, "QQQ", 5)
    env.store.open_lot(Lot("ghost", "etf_dip_buy", "XLF", Side.SHORT, 7, D1, 40.0))
    env.world.inject_position("QQQ", 8)
    env.world.bars["ZZZ"] = env.world.bars["SPY"]
    env.world.inject_position("ZZZ", -3)
    assert execution.reconcile_positions(env.store, env.broker) == [
        execution.Mismatch("QQQ", 5, 8), execution.Mismatch("XLF", -7, 0),
        execution.Mismatch("ZZZ", 0, -3)]


def test_fills_waiting_for_settlement_can_be_counted_as_expected(env):
    now = env.go(D1, 15, 52)
    env.store.start_run("monitor", D1, config_fingerprint="f", code_version="v")
    lot = held_lot(env, "AAPL", 10, sleeve="stock_dip_buy")
    execution.submit_exits([lot], kind="flat", reason="operator_flatten", broker=env.broker,
                           store=env.store, run_id="monitor-2026-01-05",
                           session=env.world.session(D1), now=now, prices={"AAPL": 200.0})
    assert execution.reconcile_positions(env.store, env.broker) == [
        execution.Mismatch("AAPL", 10, 0)]
    assert execution.reconcile_positions(env.store, env.broker, include_unsettled=True,
                                         since=D1) == []


def test_foreign_orders_are_found_and_left_alone(env):
    now = env.go(D1, 15, 44)
    env.world.inject_foreign_order("AAPL", "buy", 3, limit_price=150.0)
    submit(env, plan_of(D1, [enter("QQQ", 10, 50.0)]), now)
    foreign = execution.foreign_orders(env.broker)
    assert [(order.client_order_id, order.symbol) for order in foreign] == [("manual-1", "AAPL")]
    assert env.world.orders["manual-1"].status == "new"


# --------------------------------------------------------------------------
# Regressions from the review
# --------------------------------------------------------------------------

def test_a_cls_refusal_for_another_reason_is_a_plain_rejection(tmp_path):
    flags = {"AAPL": Instrument("AAPL", Group.STOCK, tradable=True, shortable=False)}
    env = Env.build(tmp_path, make_bars(BARS), flags=flags)
    now = env.go(D1, 15, 44)
    result = submit(env, plan_of(D1, [enter("AAPL", 5, 200.0, Side.SHORT, "stock_dip_buy")],
                                 [enter("SPY", 10, 100.0)]), now)
    assert [order_id for order_id, _ in result.rejected] == ["bk-20260105-close-AAPL-s"]
    assert not result.moc_fallback and not execution.moc_unsupported(env.store, D1)
    assert "bk-20260105-close-AAPL-s-r1" not in env.world.orders
    assert env.world.orders["bk-20260105-close-SPY-b"].time_in_force == "cls"
    assert env.notifier.titles("warning") == ["1 order(s) rejected or unanswered"]
    env.store.close()


def test_the_cls_window_is_judged_when_each_order_is_sent(env):
    start = env.go(D1, 15, 44)
    env.world.set_time(at(D1, 15, 51))                   # the run was slow: past the cutoff
    result = submit(env, plan_of(D1, [enter("QQQ", 10, 50.0)], [enter("SPY", 3, 100.0)]), start)
    assert {o.time_in_force for o in env.world.orders.values()} == {"day"}
    assert not result.rejected and not execution.moc_unsupported(env.store, D1)


class LateClsRefusal(SimBroker):
    """Refuses a cls order as past the cutoff, the way a slow submission would meet."""

    def submit(self, request):
        if request.time_in_force == "cls":
            self.world.set_time(at(D1, 15, 50))
            raise BrokerRejected("orders are not accepted after the cutoff")
        return super().submit(request)


def test_a_refusal_met_after_the_cutoff_falls_back_without_flagging_the_account(env):
    now = env.go(D1, 15, 44)
    result = submit(env, plan_of(D1, [enter("QQQ", 10, 50.0)]), now,
                    broker=LateClsRefusal(env.world))
    assert result.order_ids == {"QQQ": "bk-20260105-close-QQQ-b-r1"} and result.moc_fallback
    assert not result.rejected and not execution.moc_unsupported(env.store, D1)


def test_the_order_cap_counts_a_fallback_and_its_cls_order_once(env):
    now = env.go(D1, 15, 44)
    env.world.reject_next("QQQ", "cls orders are not supported for this account")
    result = submit(env, plan_of(D1, [enter("QQQ", 10, 50.0)], [enter("SPY", 3, 100.0)]), now,
                    config=replace(EXEC, max_orders_per_run=2))
    assert result.not_sent == () and sorted(result.order_ids) == ["QQQ", "SPY"]


def test_an_exit_never_sells_more_than_the_broker_holds(env):
    now = env.go(D2, 11, 0)
    lot = held_lot(env, "AAPL", 10, sleeve="stock_dip_buy")
    short = held_lot(env, "XLF", 20, side=Side.SHORT)
    env.world.inject_position("AAPL", 0)                 # closed outside the book
    env.world.inject_position("XLF", -5)
    sent = execution.submit_exits([lot, short], kind="flat", reason="operator_flatten",
                                  broker=env.broker, store=env.store, run_id="flatten",
                                  session=env.world.session(D2), now=now, prices={})
    assert [(order_id, status) for order_id, status, _ in sent] == [
        ("bk-20260106-flat-AAPL-s", "not_sent"), ("bk-20260106-flat-XLF-b", "not_sent")]
    assert env.world.orders == {} and env.store.orders(D2) == []


# --------------------------------------------------------------------------
# Regressions from the second review
# --------------------------------------------------------------------------

class Dies(SimBroker):
    """The process dies at every submission: nothing reaches the broker."""

    def submit(self, request):
        raise RuntimeError("process killed")


def test_an_order_netted_again_on_resume_replaces_the_unsent_intent(env):
    now = env.go(D2, 15, 44)
    lot = held_lot(env, "SPY", 100, price=101.0)
    plan = plan_of(D2, [leave(lot, 102.0), enter("SPY", 30, 102.0, sleeve="index_weak_close")])
    with pytest.raises(RuntimeError):
        submit(env, plan, now, broker=Dies(env.world))
    # On resume the entry is no longer allowed: the exit alone is sent.
    exit_only = plan_of(D2, [leave(lot, 102.0)])
    result = submit(env, exit_only, env.go(D2, 15, 45))
    assert result.order_ids == {"SPY": "bk-20260106-close-SPY-s-r1"} and not result.moc_fallback
    assert {key: (o.qty, o.time_in_force) for key, o in env.world.orders.items()} == {
        "bk-20260106-close-SPY-s-r1": (100, "cls")}
    rows = {row["client_order_id"]: row for row in env.store.orders(D2)}
    stale = rows["bk-20260106-close-SPY-s"]
    assert (stale["status"], stale["reject_reason"]) == (
        "canceled", "superseded on resume by an order netted again") and stale["settled_at"]
    done = settle(env, D2, env.go(D2, 16, 20))
    assert [item.lot_id for item in done.closed] == [lot.lot_id] and not done.problems


@pytest.mark.parametrize("reason", ["unsupported order type", "TIF not allowed for this account",
                                    "closing orders are not accepted after 15:50"])
def test_a_cls_exit_refused_for_an_unknown_reason_falls_back_to_a_limit(env, reason):
    now = env.go(D1, 15, 44)
    lot = held_lot(env, "XLF", 50)
    env.world.reject_next("XLF", reason)
    result = submit(env, plan_of(D1, [leave(lot, 40.0)]), now)
    assert result.order_ids == {"XLF": "bk-20260105-close-XLF-s-r1"} and result.moc_fallback
    assert result.rejected == () and "Exit not sent" not in env.notifier.titles()


@pytest.mark.parametrize("reason", ["insufficient qty available for order",
                                    "potential wash trade detected. use complex orders"])
def test_a_cls_exit_refused_for_the_order_itself_is_rejected_and_alerted(env, reason):
    now = env.go(D1, 15, 44)
    lot = held_lot(env, "XLF", 50)
    env.world.reject_next("XLF", reason)
    result = submit(env, plan_of(D1, [leave(lot, 40.0)]), now)
    assert result.rejected == (("bk-20260105-close-XLF-s", reason),) and not result.moc_fallback
    assert len(env.world.orders) == 0
    level, title, body = env.notifier.sent[-1]
    assert (level, title) == ("critical", "Exit not sent") and lot.lot_id in body


def test_an_entry_refused_for_an_unknown_reason_is_still_a_plain_rejection(env):
    env.world.reject_next("QQQ", "unsupported order type")
    result = submit(env, plan_of(D1, [enter("QQQ", 10, 50.0)]), env.go(D1, 15, 44))
    assert result.rejected == (("bk-20260105-close-QQQ-b", "unsupported order type"),)
    assert len(env.world.orders) == 0 and "Exit not sent" not in env.notifier.titles()


class LosesFirst(SimBroker):
    """The first submission times out and never reaches the broker."""

    def submit(self, request):
        if not getattr(self, "lost", False):
            self.lost = True
            raise BrokerUnavailable("read timed out")
        return super().submit(request)


def test_an_unanswered_exit_is_looked_up_and_sent_again_in_the_same_pass(env):
    now = env.go(D1, 15, 44)
    lot = held_lot(env, "XLF", 50)
    result = submit(env, plan_of(D1, [leave(lot, 40.0)]), now,
                    broker=LosesFirst(env.world))
    assert result.unknown == () and result.accepted == ("bk-20260105-close-XLF-s",)
    assert list(env.world.orders) == ["bk-20260105-close-XLF-s"]


def test_an_exit_still_unanswered_after_the_pass_is_a_critical_alert(env):
    now = env.go(D1, 15, 44)
    lot = held_lot(env, "XLF", 50)
    result = submit(env, plan_of(D1, [leave(lot, 40.0)]), now,
                    broker=Unanswering(env.world))
    assert result.unknown == ("bk-20260105-close-XLF-s",)
    level, title, body = env.notifier.sent[-1]
    assert (level, title) == ("critical", "Exit not sent") and lot.lot_id in body


class ClockFailsAfterRefusal(SimBroker):
    """The broker's clock cannot be read once an order has been refused."""

    def submit(self, request):
        try:
            return super().submit(request)
        except BrokerRejected:
            self.broken = True
            raise

    def clock(self):
        if getattr(self, "broken", False):
            raise BrokerUnavailable("clock endpoint timed out")
        return super().clock()


def test_an_unreadable_clock_after_a_refusal_is_not_taken_for_the_cutoff(env):
    env.world.reject_next("QQQ", "account is not allowed to short")
    result = submit(env, plan_of(D1, [enter("QQQ", 10, 50.0, Side.SHORT)]), env.go(D1, 15, 44),
                    broker=ClockFailsAfterRefusal(env.world))
    assert result.rejected == (("bk-20260105-close-QQQ-s", "account is not allowed to short"),)
    assert not result.moc_fallback and len(env.world.orders) == 0


class NoClock(SimBroker):
    def clock(self):
        raise BrokerUnavailable("clock endpoint timed out")


def test_an_unreadable_clock_inside_the_window_still_sends_cls_and_warns(env):
    result = submit(env, plan_of(D1, [enter("QQQ", 10, 50.0)]), env.go(D1, 15, 44),
                    broker=NoClock(env.world))
    assert [(o.type, o.time_in_force) for o in env.world.orders.values()] == [("market", "cls")]
    assert result.accepted and env.notifier.titles("warning") == ["Broker clock unreadable"]


# --------------------------------------------------------------------------
# Submissions that went unanswered, and those never posted
# --------------------------------------------------------------------------

class Ghost(SimBroker):
    """Base-id submissions get no answer and are lost in transit for now;
    ``deliver`` lets the broker process them after all.  ``symbols`` limits
    the loss to those symbols."""

    symbols: frozenset[str] | None = None

    def submit(self, request):
        if not request.client_order_id.rsplit("-", 1)[-1].startswith("r") and (
                self.symbols is None or request.symbol in self.symbols):
            self.lost = [*getattr(self, "lost", []), request]
            raise BrokerUnavailable("read timed out")
        return super().submit(request)

    def deliver(self) -> None:
        world = self.world
        for request in self.lost:
            order = BrokerOrder(request.client_order_id, "late-1", request.symbol, request.side,
                                request.qty, request.type, request.time_in_force, "accepted",
                                submitted_at=world.now)
            world.orders[order.client_order_id] = order
            if request.time_in_force == "day":
                bar = world.provisional(request.symbol, world.current_session(), world.now)
                world._take(order, bar.bid if request.side == "sell" else bar.ask)


def test_an_unanswered_cls_exit_is_never_replaced_or_settled_after_the_cutoff(env):
    now = env.go(D1, 15, 44)
    lot = held_lot(env, "XLF", 50)
    plan, broker = plan_of(D1, [leave(lot, 40.0)]), Ghost(env.world)
    assert submit(env, plan, now, broker=broker).unknown == (
        "bk-20260105-close-XLF-s",)
    # A later pass after the cls cutoff: the order may still reach the broker,
    # so no -r1 limit order goes out and the intent is not retired.
    later = submit(env, plan, env.go(D1, 15, 52), broker=broker)
    assert later.unknown == ("bk-20260105-close-XLF-s",) and not later.moc_fallback
    rows = env.store.orders(D1)
    assert [(row["client_order_id"], row["status"], row["settled_at"]) for row in rows] == [
        ("bk-20260105-close-XLF-s", "intent", None)]
    assert env.world.orders == {}
    broker.deliver()                                    # the first POST arrives after all
    done = settle(env, D1, env.go(D1, 16, 20))
    assert [item.lot_id for item in done.closed] == [lot.lot_id] and not done.problems
    assert execution.reconcile_positions(env.store, env.broker) == []


def test_an_unanswered_cls_order_netted_again_is_not_replaced(env):
    now = env.go(D2, 15, 44)
    lot = held_lot(env, "SPY", 100, price=101.0)
    broker = Ghost(env.world)
    plan = plan_of(D2, [leave(lot, 102.0), enter("SPY", 30, 102.0, sleeve="index_weak_close")])
    submit(env, plan, now, broker=broker)
    result = submit(env, plan_of(D2, [leave(lot, 102.0)]), env.go(D2, 15, 45), broker=broker)
    assert result.unknown == ("bk-20260106-close-SPY-s",)
    assert [row["client_order_id"] for row in env.store.orders(D2)] == ["bk-20260106-close-SPY-s"]


def test_a_pending_pass_journals_and_alerts_only_what_it_learned(env):
    env.go(D1, 15, 44)
    xlf = held_lot(env, "XLF", 50)
    qqq = held_lot(env, "QQQ", 10, Side.SHORT, price=50.0)
    plan = plan_of(D1, [leave(xlf, 40.0)], [leave(qqq, 50.0)])
    broker = Ghost(env.world)
    broker.symbols = frozenset({"XLF"})
    env.world.reject_next("QQQ", "insufficient buying power")
    for minute in (44, 45, 46):
        result = submit(env, plan, env.go(D1, 15, minute), broker=broker)
        assert result.rejected == (("bk-20260105-close-QQQ-b", "insufficient buying power"),)
        assert result.unknown == ("bk-20260105-close-XLF-s",)
    kinds = [row["kind"] for row in env.store.events(min_level="warning")]
    assert kinds.count("order_rejected") == 1 and kinds.count("exit_not_sent") == 1
    assert env.notifier.titles() == ["2 order(s) rejected or unanswered", "Exit not sent"]


class ClockDown(SimBroker):
    """The adapter's own clock check fails before it posts anything."""

    def submit(self, request):
        raise NotSent("not sent: the broker clock could not be read (timed out)")


def test_a_submission_that_never_posted_leaves_the_id_clean_for_the_next_pass(env):
    now = env.go(D1, 15, 44)
    lot = held_lot(env, "XLF", 50)
    plan = plan_of(D1, [leave(lot, 40.0)])
    first = submit(env, plan, now, broker=ClockDown(env.world))
    assert first.unknown == ("bk-20260105-close-XLF-s",)
    assert not execution.unknown_outcome(env.store, "bk-20260105-close-XLF-s")
    # After the cutoff the clean intent may be replaced by its limit order.
    later = submit(env, plan, env.go(D1, 15, 52))
    assert later.order_ids == {"XLF": "bk-20260105-close-XLF-s-r1"} and later.moc_fallback


def test_an_unanswered_catastrophe_exit_stays_pending_and_blocks_a_second_exit(env):
    now = env.go(D1, 11, 0)
    lot = held_lot(env, "AAPL", 10, sleeve="stock_dip_buy", price=200.0)
    broker = Ghost(env.world)
    env.store.start_run("monitor", D1, config_fingerprint="f", code_version="v")
    sent = execution.submit_exits([lot], kind=execution.CAT_KIND, reason="catastrophe_exit",
                                  broker=broker, store=env.store, run_id=f"monitor-{D1}", now=now,
                                  session=env.world.session(D1), prices={"AAPL": 150.0})
    assert sent[0][:2] == ("bk-20260105-cat-AAPL-s", "unknown")
    done = settle(env, D1, now, only_kinds=execution.INTRADAY_KINDS)
    assert done.pending == ("bk-20260105-cat-AAPL-s",) and not done.settled
    again = execution.submit_exits([lot], kind=execution.CAT_KIND, reason="catastrophe_exit",
                                   broker=broker, store=env.store, run_id=f"monitor-{D1}",
                                   now=env.go(D1, 11, 5), session=env.world.session(D1),
                                   prices={"AAPL": 150.0})
    assert again[0][:2] == ("bk-20260105-cat-AAPL-s", "not_sent")
    assert "may still reach the broker" in again[0][2]
    broker.deliver()
    booked = settle(env, D1, env.go(D1, 11, 10), only_kinds=execution.INTRADAY_KINDS)
    assert [item.lot_id for item in booked.closed] == [lot.lot_id]
    assert env.world.positions.get("AAPL", 0) == 0 and env.store.open_lots() == []
