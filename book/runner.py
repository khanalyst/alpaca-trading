"""The daily cycles: close run, reconcile run, monitor, and the loop that
schedules them.

Every cycle takes ``now`` and its collaborators as arguments, so the
simulator drives exactly the code that trades.  ``run_close`` is written to be
read top to bottom: each safety decision is one named step.

Order of trust: the journal is written before the broker is asked to do
anything, the broker's answer is fetched by client order id, and lots only
change in ``execution.settle``.
"""

from __future__ import annotations

import fcntl
import functools
import json
import logging
import signal
import threading
import time as time_module
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

import pandas as pd

from . import execution, outbox, risk
from .alerts import NullNotifier
from .alpaca import BrokerError
from .config import Config
from .interfaces import Broker, MarketData, Notifier
from .models import (BAR_COLUMNS, NEW_YORK, UTC, AccountSnapshot, Action, BookPlan, Decision,
                     Exposure, Group, Instrument, Lot, OrderIntent, Quote, RiskMode, SessionDay,
                     Side, SleeveContext, SleeveOutput, to_jsonable)
from .portfolio import exposure, plan_book
from .report import BENCHMARK_CLOSES_KEY, EVALUATION_START_KEY
from .sim import SimBroker, SimMarketData, SimWorld
from .sleeves import build_sleeves
from .store import INTENT_STATUS, Store
from .universe import build_instruments
from .version import code_version

log = logging.getLogger(__name__)

CLOSE_RETRY = timedelta(seconds=60)            # pause before a failed close run is tried again
RECONCILE_RETRY = timedelta(minutes=5)
RECONCILE_GIVE_UP = timedelta(minutes=60)      # then closes are replaced by stand-ins
CAT_MARGIN = timedelta(minutes=5)              # no catastrophe exit this close to open or decision
CORPORATE_ACTION_MOVE = 0.35
LOCK_FILE = "trader.lock"
_PLAN_KEY = "close_plan"
_FLAGS_KEY = "asset_flags"
_MISMATCH_KEY = "monitor_mismatches"           # the last set of breaks the monitor reported
_MISSED_KEY = "missed_close_alerted"           # sessions already alerted as missed


class RunAbort(RuntimeError):
    """A cycle cannot go on safely; nothing further is sent."""


class LockBusy(RuntimeError):
    """Another process is working on the same journal right now."""


@contextmanager
def trader_lock(runtime_dir: Path | str) -> Iterator[None]:
    """Hold the journal's exclusive advisory lock (``<runtime_dir>/trader.lock``)
    for one cycle or one operator command that trades, so that the service and
    a manual command never work on the same orders at once.  A second process
    fails at once instead of waiting."""
    path = Path(runtime_dir) / LOCK_FILE
    with open(path, "a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LockBusy(f"another process is working on this journal ({path} is locked); "
                           "try again when it has finished") from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _exclusive(cycle: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Run a cycle under the journal's lock."""
    @functools.wraps(cycle)
    def locked(now: datetime, **deps: Any) -> dict[str, Any]:
        with trader_lock(deps["store"].runtime_dir):
            return cycle(now, **deps)
    return locked


# --------------------------------------------------------------------------
# Small shared steps
# --------------------------------------------------------------------------

def todays_session(broker: Broker, now: datetime) -> SessionDay | None:
    """The broker calendar's session for the New York date of ``now``."""
    return session_on(broker, now.astimezone(NEW_YORK).date())


def session_on(broker: Broker, day: date) -> SessionDay | None:
    days = broker.calendar(day, day)
    return days[0] if days and days[0].session_date == day else None


def _say(store: Store, notifier: Notifier, now: datetime, level: str, kind: str, title: str,
         body: str = "", *, key: str | None = None) -> None:
    """Journal an operator-facing event and send it as an alert."""
    store.log_event(level, kind, f"{title}. {body}".strip() if body else title, ts=now)
    notifier.send(level, title, body, key=key)


def _log_failure(what: str, exc: BaseException) -> None:
    """One log line; the traceback only with debug logging (``--debug``)."""
    log.error("%s failed: %s: %s", what, type(exc).__name__, exc,
              exc_info=exc if log.isEnabledFor(logging.DEBUG) else None)


def _beat(store: Store, mode: RiskMode, now: datetime, detail: Mapping[str, Any]) -> None:
    store.write_heartbeat("ok" if mode is RiskMode.RUNNING else mode.value, dict(detail), now)


def _apply_risk(store: Store, notifier: Notifier, broker: Broker, config: Config, day: date,
                now: datetime) -> tuple[AccountSnapshot, RiskMode]:
    """Evaluate the automatic risk rules on the current account, alert every
    change, and return the account with the mode now in force."""
    account = broker.account()
    for change in risk.evaluate(store, account, day, config.risk):
        notifier.send(change.level, f"Risk mode {change.mode.value}", change.reason)
    return account, risk.current_mode(store, day)


def _instruments(broker: Broker, store: Store, config: Config, day: date, *,
                 refresh: bool = False) -> dict[str, Instrument]:
    """The universe with the broker's tradable and shortable flags.  The flags
    are kept in journal state for the session; the close run refreshes them,
    because shortability is a daily list that can change during the day."""
    cached = store.get_state(_FLAGS_KEY) or {}
    if refresh or cached.get("session") != day.isoformat():
        flags = broker.asset_flags(sorted(config.universe.groups()))
        cached = {"session": day.isoformat(),
                  "flags": {symbol: [item.tradable, item.shortable, item.easy_to_borrow]
                            for symbol, item in flags.items()}}
        store.set_state(_FLAGS_KEY, cached)
    flags = {symbol: Instrument(symbol, Group.STOCK, tradable=bool(values[0]),
                                shortable=bool(values[1]), easy_to_borrow=bool(values[2]))
             for symbol, values in cached["flags"].items()}
    return build_instruments(config.universe, flags)


@dataclass
class _Market:
    frames: dict[str, pd.DataFrame]     # history plus today's provisional row
    prices: dict[str, float]            # provisional last, else the latest close
    quotes: dict[str, Quote]            # fresh two-sided quotes only
    live: set[str]                      # symbols with a provisional bar today


def _load_market(data: MarketData, broker: Broker, config: Config, session: SessionDay,
                 now: datetime, symbols: Sequence[str]) -> _Market:
    """Daily history with today's provisional bar appended as the last row."""
    day = session.session_date
    span = broker.calendar(day - timedelta(days=config.data.history_bars * 2 + 30), day)
    start = span[max(0, len(span) - config.data.history_bars - 1)].session_date if span else day
    history = data.daily_bars(symbols, start, day)
    bars = data.session_bars(symbols, session, now)
    stamp = pd.Timestamp(day)
    market = _Market({}, {}, {}, set(bars))
    for symbol, frame in history.items():
        frame = frame[frame.index < stamp]              # history never includes today
        if len(frame):
            market.prices[symbol] = float(frame["close"].iloc[-1])
        bar = bars.get(symbol)
        if bar is not None:
            row = pd.DataFrame([[bar.open, bar.high, bar.low, bar.last, bar.volume]],
                               index=pd.DatetimeIndex([stamp]), columns=list(BAR_COLUMNS),
                               dtype=float)
            frame = pd.concat([frame, row])
        market.frames[symbol] = frame
    for symbol, bar in bars.items():
        market.prices[symbol] = bar.last
        if bar.bid is not None and bar.ask is not None:
            market.quotes[symbol] = Quote(symbol, bar.bid, bar.ask, bar.asof)
    return market


def _plan_from_state(store: Store, run_id: str) -> BookPlan | None:
    """The plan this run already journalled, if it got that far.  A resumed
    run submits the decisions it made, never a fresh set."""
    saved = store.get_state(_PLAN_KEY) or {}
    if saved.get("run_id") != run_id:
        return None

    def decision(raw: Mapping[str, Any]) -> Decision:
        return Decision(raw["sleeve"], raw["symbol"], Action(raw["action"]), Side(raw["side"]),
                        int(raw["qty"]), float(raw["ref_price"] or 0.0), raw["reason"],
                        raw["detail"], float(raw["strength"] or 0.0), raw["lot_id"],
                        dict(raw["signal"]))

    plan = saved["plan"]
    orders = tuple(OrderIntent(raw["symbol"], raw["side"], int(raw["qty"]),
                               float(raw["ref_price"]),
                               tuple(decision(part) for part in raw["parts"]))
                   for raw in plan["orders"])
    return BookPlan(date.fromisoformat(plan["session_date"]),
                    tuple(decision(raw) for raw in plan["decisions"]), orders,
                    Exposure(**plan["exposure_before"]), Exposure(**plan["exposure_after"]))


def _run_detail(run: Mapping[str, Any]) -> dict[str, Any]:
    try:
        detail = json.loads(run["detail"])
    except (TypeError, ValueError):
        detail = {"status": run["status"], "detail": run["detail"]}
    return {**detail, "already_completed": True}


def _completed(store: Store, kind: str, day: date) -> bool:
    run = store.get_run(kind, day)
    return run is not None and run["status"] == "completed"


def _close_deadline(session: SessionDay, config: Config) -> datetime:
    """The last moment a close run may still start.  In the MOC style that is
    when the limit fallback would have to go out; in the limit style, whose
    run starts at that very time, it is one minute before the close."""
    ex = config.execution
    minutes = ex.limit_minutes_before_close if ex.style == "moc" else 1
    return session.close - timedelta(minutes=minutes)


# --------------------------------------------------------------------------
# Close run
# --------------------------------------------------------------------------

@_exclusive
def run_close(now: datetime, *, broker: Broker, data: MarketData, store: Store,
              notifier: Notifier, config: Config) -> dict[str, Any]:
    """Decide and send the session's orders.  Idempotent per session: a
    completed run is returned as it was, an unfinished or failed one is
    resumed, and deterministic order ids make the resumption safe."""
    session = todays_session(broker, now)
    if session is None or not session.open <= now < session.close:
        return {"status": "not_in_session"}
    day = session.session_date
    earlier = store.get_run("close", day)
    if earlier is not None and earlier["status"] == "completed":
        return _run_detail(earlier)
    if now > _close_deadline(session, config):
        _alert_missed_close(store, notifier, now, day,
                            f"It is {now.astimezone(NEW_YORK):%H:%M} New York, too late to decide "
                            f"and send the orders of {day}. Nothing was sent.")
        return {"status": "too_late", "session_date": day.isoformat()}
    run = store.start_run("close", day, config_fingerprint=config.fingerprint(),
                          code_version=code_version())
    try:
        summary = _close_cycle(now, session, run["run_id"], broker=broker, data=data,
                               store=store, notifier=notifier, config=config)
    except Exception as exc:  # noqa: BLE001 - journal it, alert, leave the run retryable
        _log_failure("close run", exc)
        store.finish_run(run["run_id"], "failed", f"{type(exc).__name__}: {exc}")
        _say(store, notifier, now, "critical", "close_run_failed", "Close run failed",
             f"{type(exc).__name__}: {exc}. It can be retried until the window closes.",
             key=f"close-failed-{day}")
        return {"status": "failed", "session_date": day.isoformat(), "error": str(exc)}
    # A killed run is not a completed one: after `unkill` inside the window the
    # session's exits can still be sent by calling run_close again.
    store.finish_run(run["run_id"], summary["status"], json.dumps(summary))
    if summary["status"] == "completed" and store.get_state(EVALUATION_START_KEY) is None:
        store.set_state(EVALUATION_START_KEY, day.isoformat())
    return summary


def _close_cycle(now: datetime, session: SessionDay, run_id: str, *, broker: Broker,
                 data: MarketData, store: Store, notifier: Notifier,
                 config: Config) -> dict[str, Any]:
    day, benchmark = session.session_date, config.evaluation.benchmark
    summary: dict[str, Any] = {"status": "completed", "session_date": day.isoformat()}

    # Risk first.  KILLED sends nothing at all, exits included.
    account, mode = _apply_risk(store, notifier, broker, config, day, now)
    summary["risk_mode"] = mode.value
    if not risk.orders_allowed(mode):
        store.log_event("warning", "close_run_killed",
                        "Close run skipped: the runner is killed, no order was sent.", ts=now)
        _beat(store, mode, now, {"cycle": "close", "session_date": day.isoformat()})
        return {**summary, "status": "killed"}

    # The account's own flags.  A blocked account gets no order; one that
    # cannot sell short gets no short entry.
    if account.trading_blocked:
        raise RunAbort("trading is blocked on the account; no order was sent")
    shorts_allowed = account.shorting_enabled
    if not shorts_allowed:
        _say(store, notifier, now, "warning", "shorting_disabled", "Account cannot sell short",
             "The account has shorting disabled, so every short entry is skipped as not "
             "shortable. Exits of short lots continue.", key=f"shorting-disabled-{day}")

    # Universe and data.  Without the benchmark's bar the day cannot be judged.
    instruments = _instruments(broker, store, config, day, refresh=True)
    if not shorts_allowed:
        instruments = {symbol: replace(item, shortable=False, easy_to_borrow=False)
                       for symbol, item in instruments.items()}
    lots = store.open_lots()
    symbols = sorted(set(instruments) | {lot.symbol for lot in lots} | {benchmark})
    market = _load_market(data, broker, config, session, now, symbols)
    if benchmark not in market.live:
        raise RunAbort(f"no data for the benchmark {benchmark}; no order was sent")
    if getattr(data, "last_history_feed", "sip") != "sip":
        _say(store, notifier, now, "warning", "history_feed", "Daily history is not from SIP",
             "Volumes from the fallback feed are a fraction of the tape, so the dollar-volume "
             "filter will refuse most stocks.", key=f"history-feed-{day}")

    # Intraday exits that have filled become lot changes before anything is compared.
    execution.settle(day, broker=broker, store=store, official_closes=market.prices,
                     benchmark_symbol=benchmark, now=now, only_kinds=execution.INTRADAY_KINDS)
    lots = store.open_lots()

    # Reconcile.  The journal is only trusted where it matches the broker.
    blocked, frozen = _blocked_symbols(broker, store, notifier, now, day, instruments, market)
    allowed, block_reason = risk.entries_allowed(mode)
    if "unreconciled_position" in blocked.values():
        allowed, block_reason = False, "unreconciled_position"

    # Decide, once.  A resumed run reuses the plan it journalled, less what the
    # mode and the blocks of this attempt no longer allow.
    plan = _plan_from_state(store, run_id)
    if plan is not None:
        plan, withheld = _recheck_resumed_plan(plan, store, broker, day, allowed, block_reason,
                                               frozen, shorts_allowed)
        _alert_withheld_exits(store, notifier, now, withheld, frozen)
        with store.transaction():
            store.record_decisions(run_id, day, plan.decisions, market.quotes)
            store.set_state(_PLAN_KEY, {"run_id": run_id, "plan": to_jsonable(plan)})
    else:
        outputs, withheld = _evaluate_sleeves(config, day, market.frames, instruments, lots, frozen)
        _warn_about_undecided_lots(store, notifier, now, lots, market, withheld, frozen)
        plan = plan_book(
            session_date=day, outputs=outputs,
            sleeves={item.name: item for item in config.enabled_sleeves()}, open_lots=lots,
            prices=market.prices, instruments=instruments, equity=account.equity,
            portfolio=config.portfolio, entries_allowed=allowed,
            entries_block_reason=block_reason, blocked_symbols=blocked,
            spreads_bps={symbol: quote.spread_bps for symbol, quote in market.quotes.items()},
            max_spread_bps=config.execution.max_spread_bps, buying_power=account.buying_power)
        with store.transaction():
            store.record_decisions(run_id, day, plan.decisions, market.quotes)
            store.set_state(_PLAN_KEY, {"run_id": run_id, "plan": to_jsonable(plan)})

    # Send.  Intent first, exits before entries, one rejection never stops the rest.
    sent = execution.submit_plan(plan, broker=broker, store=store, run_id=run_id,
                                 session=session, now=now, quotes=market.quotes,
                                 execution_config=config.execution, notifier=notifier)
    store.record_decisions(run_id, day, plan.decisions, market.quotes, sent.order_ids)

    # Tell the analyst and the operator.  Neither can fail the run.
    try:
        outbox.write_decision_packet(
            store, session_date=day, generated_at=now, run_id=run_id, config=config,
            code_version=code_version(), risk_mode=mode, account=account, plan=plan,
            instruments=instruments, quotes=market.quotes, order_ids=sent.order_ids, data=data)
    except Exception as exc:  # noqa: BLE001 - observability fails open
        _say(store, notifier, now, "warning", "outbox_failed", "Decision packet not written",
             f"{type(exc).__name__}: {exc}")
    count = {action: sum(1 for item in plan.decisions if item.action is action)
             for action in Action}
    summary.update(
        entries=count[Action.ENTER_LONG] + count[Action.ENTER_SHORT], exits=count[Action.EXIT],
        skips=count[Action.SKIP], orders=len(sent.order_ids), rejected=list(sent.rejected),
        unknown=list(sent.unknown), not_sent=list(sent.not_sent), moc_fallback=sent.moc_fallback,
        blocked_symbols=blocked, entries_block_reason=block_reason,
        exposure_after=to_jsonable(plan.exposure_after))
    _beat(store, mode, now, {"cycle": "close", "session_date": day.isoformat()})
    missing = sum(1 for reason in blocked.values() if reason == "no_data")
    notifier.send("info", f"Close run {day}",
                  f"{summary['entries']} entries, {summary['exits']} exits, {summary['skips']} "
                  f"skips, {summary['orders']} orders, {len(sent.rejected)} rejected. "
                  f"Mode {mode.value}." + (f" Entries blocked: {block_reason}."
                                           if block_reason else "")
                  + (f" {missing} symbols without data." if missing else ""))
    return summary


def _blocked_symbols(broker: Broker, store: Store, notifier: Notifier, now: datetime, day: date,
                     instruments: Mapping[str, Instrument],
                     market: _Market) -> tuple[dict[str, str], dict[str, str]]:
    """(symbols closed to new entries, symbols in which nothing is traded).

    No entry without today's bar and a fresh quote, and none in a symbol that
    a catastrophe exit left today.  No order at all, exit or entry, in a
    symbol whose position does not reconcile, that has someone else's working
    order, or that already has a working order of the book.
    """
    blocked = {symbol: "no_data" for symbol in instruments
               if symbol not in market.live or symbol not in market.quotes}
    if blocked:
        level = "critical" if len(blocked) == len(instruments) else "warning"
        _say(store, notifier, now, level, "no_data", "Market data missing",
             f"{len(blocked)} of {len(instruments)} symbols have no bar today or no fresh quote "
             f"and get no entry: {', '.join(sorted(blocked))}.", key=f"no-data-{day}")
    blocked.update({row["symbol"]: "catastrophe_exit_today" for row in store.orders(day)
                    if execution.order_kind(row["client_order_id"]) == execution.CAT_KIND})
    frozen: dict[str, str] = {}
    for order in broker.open_orders():
        own = order.client_order_id.startswith(execution.OWN_ORDER_PREFIX)
        if not own:
            frozen[order.symbol] = "foreign_order"
        elif execution.order_kind(order.client_order_id) != execution.CLOSE_KIND:
            frozen.setdefault(order.symbol, "open_order")
    # Fills of today's own orders that are not booked yet count as expected (a
    # resumed run, an intraday exit still working); an earlier session's do not.
    mismatches = execution.reconcile_positions(store, broker, include_unsettled=True, since=day)
    for item in mismatches:
        frozen[item.symbol] = "unreconciled_position"
    foreign = sorted(symbol for symbol, reason in frozen.items() if reason == "foreign_order")
    if foreign:
        _say(store, notifier, now, "critical", "foreign_order", "Foreign open order",
             f"Orders that are not the book's are working in {', '.join(foreign)}. They are left "
             "alone and nothing is traded in those symbols.", key=f"foreign-{day}")
    if mismatches:
        lines = ", ".join(f"{item.symbol} (journal {item.journal_qty}, broker {item.broker_qty})"
                          for item in mismatches)
        _say(store, notifier, now, "critical", "unreconciled_position",
             "Positions do not reconcile",
             f"{lines}. New entries are blocked for this run and lots in these symbols are not "
             "exited automatically; use `adopt` after checking the account.",
             key=f"unreconciled-{day}")
    blocked.update(frozen)
    return blocked, frozen


def _evaluate_sleeves(config: Config, day: date, frames: Mapping[str, pd.DataFrame],
                      instruments: Mapping[str, Instrument], lots: Sequence[Lot],
                      frozen: Mapping[str, str]) -> tuple[dict[str, SleeveOutput], list[str]]:
    """Each sleeve decides on its own lots.  Exits in frozen symbols are
    withheld (returned as lot ids) instead of being planned."""
    outputs: dict[str, SleeveOutput] = {}
    withheld: list[str] = []
    for sleeve in build_sleeves(config):
        own = tuple(lot for lot in lots if lot.sleeve == sleeve.name)
        output = sleeve.evaluate(SleeveContext(day, frames, instruments, own))
        withheld += [item.lot_id for item in output.exits if item.symbol in frozen]
        outputs[sleeve.name] = replace(output, exits=tuple(
            item for item in output.exits if item.symbol not in frozen))
    return outputs, withheld


def _warn_about_undecided_lots(store: Store, notifier: Notifier, now: datetime,
                               lots: Sequence[Lot], market: _Market, withheld: Sequence[str],
                               frozen: Mapping[str, str]) -> None:
    blind = sorted({lot.symbol for lot in lots if lot.symbol not in market.live})
    if blind:
        store.log_event("warning", "no_data_for_held_symbol",
                        f"No bar today for held symbol(s) {', '.join(blind)}; their lots cannot "
                        "be judged and produce no exit this session.", ts=now)
    _alert_withheld_exits(store, notifier, now, withheld, frozen)


def _alert_withheld_exits(store: Store, notifier: Notifier, now: datetime,
                          withheld: Sequence[str], frozen: Mapping[str, str]) -> None:
    if withheld:
        _say(store, notifier, now, "critical", "exit_withheld", "Exit withheld",
             f"Lots {', '.join(withheld)} were due to exit but their symbols are frozen "
             f"({', '.join(sorted(set(frozen.values())))}). They are left for the operator.")


def _skipped(item: Decision, reason: str) -> Decision:
    return replace(item, action=Action.SKIP, qty=0, reason=reason,
                   detail=f"Skipped when the run resumed: {reason}.")


def _recheck_resumed_plan(plan: BookPlan, store: Store, broker: Broker, day: date,
                          allowed: bool, block_reason: str, frozen: Mapping[str, str],
                          shorts_allowed: bool) -> tuple[BookPlan, list[str]]:
    """Filter a journalled plan through the state of this attempt.

    An order the broker already holds stands as it is.  Otherwise nothing is
    sent in a frozen symbol (its exits are withheld for the operator), an
    entry that the risk mode or the account no longer allows becomes a skip,
    and each symbol's order is netted again from what is left.  When an unsent
    intent already holds the new order's id with other shares, the symbol is
    withheld too: an id is never reused for a different order.  Returns the
    plan and the lot ids of the withheld exits.
    """
    rows = {row["client_order_id"]: row for row in store.orders(day)}

    def ids(symbol: str, side: str) -> list[str]:
        return [execution.client_order_id(day, execution.CLOSE_KIND, symbol, side, retry)
                for retry in (0, 1)]

    def at_broker(order: OrderIntent) -> bool:
        return any(key in rows and (rows[key]["status"] != INTENT_STATUS
                                    or broker.get_order(key) is not None)
                   for key in ids(order.symbol, order.side))

    original = {order.symbol: order for order in plan.orders}
    standing = {symbol for symbol, order in original.items() if at_broker(order)}

    def judged(item: Decision) -> Decision | None:
        if item.action is Action.SKIP or item.symbol in standing:
            return item
        if item.symbol in frozen:
            return None if item.action is Action.EXIT else _skipped(
                item, f"symbol_blocked:{frozen[item.symbol]}")
        if item.action is Action.ENTER_SHORT and not shorts_allowed:
            return _skipped(item, "not_shortable")
        if item.action is not Action.EXIT and not allowed:
            return _skipped(item, f"entries_blocked:{block_reason}")
        return item

    withheld = [item.lot_id or "" for item in plan.decisions
                if item.action is Action.EXIT and judged(item) is None]
    decisions = [found for item in plan.decisions if (found := judged(item)) is not None]
    orders = [original[symbol] for symbol in sorted(standing)]
    for symbol in sorted({item.symbol for item in decisions} - standing):
        parts = tuple(item for item in decisions
                      if item.symbol == symbol and item.action is not Action.SKIP)
        if symbol in original and original[symbol].parts == parts:
            orders.append(original[symbol])
            continue
        net = sum(item.side.sign * item.qty * (-1 if item.action is Action.EXIT else 1)
                  for item in parts)
        if not net:
            continue                    # nothing left, or an internal cross
        order = OrderIntent(symbol, "buy" if net > 0 else "sell", abs(net), parts[0].ref_price,
                            parts)
        if any(key in rows for key in ids(symbol, order.side)):
            withheld += [item.lot_id or "" for item in parts if item.action is Action.EXIT]
            decisions = [_skipped(item, "withheld_on_resume")
                         if item.symbol == symbol and item.action is not Action.SKIP else item
                         for item in decisions
                         if item.symbol != symbol or item.action is not Action.EXIT]
            continue
        orders.append(order)
    return replace(plan, decisions=tuple(decisions), orders=tuple(orders)), withheld


# --------------------------------------------------------------------------
# Reconcile run
# --------------------------------------------------------------------------

def _official_closes(data: MarketData, symbols: Sequence[str], day: date) -> dict[str, float]:
    stamp = pd.Timestamp(day)
    return {symbol: float(frame["close"].loc[stamp])
            for symbol, frame in data.daily_bars(symbols, day, day).items()
            if stamp in frame.index}


def _last_known(data: MarketData, symbols: Sequence[str], session: SessionDay,
                now: datetime) -> dict[str, float]:
    """Stand-in closing prices: the session's last trade, else the latest
    earlier close."""
    day = session.session_date
    out = {symbol: float(frame["close"].iloc[-1]) for symbol, frame in data.daily_bars(
        symbols, day - timedelta(days=10), day).items() if len(frame)}
    out.update({symbol: bar.last for symbol, bar in data.session_bars(symbols, session,
                                                                      now).items()})
    return out


@_exclusive
def run_reconcile(now: datetime, *, broker: Broker, data: MarketData, store: Store,
                  notifier: Notifier, config: Config,
                  session_date: date | None = None) -> dict[str, Any]:
    """Book the session's fills once the official closes are known.

    Runs from ``reconcile_minutes_after_close`` after the close and may be
    called again until every order of the session is terminal.  While the
    benchmark's official close is not published yet it records nothing and
    answers ``waiting_for_official_close``; 60 minutes after the close it
    stops waiting and uses each symbol's last known price instead.
    ``session_date`` reconciles an earlier session (catch-up after downtime).
    """
    session = session_on(broker, session_date or now.astimezone(NEW_YORK).date())
    if session is None:
        return {"status": "no_session"}
    day, benchmark = session.session_date, config.evaluation.benchmark
    if now < session.close + timedelta(minutes=config.execution.reconcile_minutes_after_close):
        return {"status": "not_due", "session_date": day.isoformat()}
    earlier = store.get_run("reconcile", day)
    if earlier is not None and earlier["status"] == "completed":
        return _run_detail(earlier)
    traded = {row["symbol"] for row in store.orders(day)} | {
        row["symbol"] for row in store.decisions(day) if row["action"] != Action.SKIP.value}
    symbols = sorted(traded | {lot.symbol for lot in store.open_lots()} | {benchmark})
    closes = _official_closes(data, symbols, day)
    # Every symbol that is booked today (orders, crosses) and the benchmark
    # wait for their official close; only lots that are merely marked may use
    # a stand-in before the limit.
    if not (traded | {benchmark}) <= set(closes) and now < session.close + RECONCILE_GIVE_UP:
        return {"status": "waiting_for_official_close", "session_date": day.isoformat()}
    stand_ins = sorted(set(symbols) - set(closes))
    if stand_ins:
        closes = {**_last_known(data, stand_ins, session, now), **closes}
    run = store.start_run("reconcile", day, config_fingerprint=config.fingerprint(),
                          code_version=code_version())
    try:
        return _reconcile_cycle(now, session, run["run_id"], closes, stand_ins, broker=broker,
                                store=store, notifier=notifier, config=config)
    except Exception as exc:  # noqa: BLE001 - journal it, alert, leave the run retryable
        _log_failure("reconcile run", exc)
        store.finish_run(run["run_id"], "failed", f"{type(exc).__name__}: {exc}")
        _say(store, notifier, now, "critical", "reconcile_run_failed", "Reconcile run failed",
             f"{type(exc).__name__}: {exc}. It will be retried.")
        return {"status": "failed", "session_date": day.isoformat(), "error": str(exc)}


def _close_mark(store: Store, day: date) -> tuple[AccountSnapshot | None, Exposure | None]:
    """The account and exposure journalled at the session's close, for a
    catch-up run, whose live account belongs to a later session."""
    for row in store.equity_closes():
        if row["session_date"] == day.isoformat():
            return (AccountSnapshot(row["equity"], row["cash"], row["buying_power"],
                                    row["last_equity"]), Exposure(row["long"], row["short"]))
    return None, None


def _reconcile_cycle(now: datetime, session: SessionDay, run_id: str,
                     closes: Mapping[str, float], stand_ins: Sequence[str], *, broker: Broker,
                     store: Store, notifier: Notifier, config: Config) -> dict[str, Any]:
    day, benchmark = session.session_date, config.evaluation.benchmark
    settled = execution.settle(day, broker=broker, store=store, official_closes=closes,
                               benchmark_symbol=benchmark, now=now)

    # A cls order is final and is never cancelled.  A limit day order of the
    # book that is still working after the close is cancelled; the next pass
    # books whatever it filled.
    rows = {row["client_order_id"]: row for row in store.orders(day)}
    for order_id in settled.pending:
        if (rows[order_id]["type"], rows[order_id]["time_in_force"]) == ("limit", "day"):
            broker.cancel(order_id)

    # The session's closing equity and the risk rules on it, unless a later
    # session has opened since (catch-up): the account no longer shows it.
    account = broker.account()
    lots = store.open_lots()
    book = exposure(lots, closes, account.equity)
    following = broker.calendar(day + timedelta(days=1), now.astimezone(NEW_YORK).date())
    current = not any(item.open <= now for item in following)
    marks = store.get_state(BENCHMARK_CLOSES_KEY) or {}
    store.set_state(BENCHMARK_CLOSES_KEY, {**marks, day.isoformat(): closes.get(benchmark)})
    if current:
        store.record_equity(now, day, "close", account, book)
        for change in risk.evaluate(store, account, day, config.risk):
            notifier.send(change.level, f"Risk mode {change.mode.value}", change.reason)
    mode = risk.current_mode(store, now.astimezone(NEW_YORK).date())

    # Fills not booked yet count as expected: this session's pending orders,
    # and in a catch-up run the later sessions' orders too.
    mismatches = execution.reconcile_positions(store, broker, include_unsettled=True, since=day)
    if mismatches:
        _say(store, notifier, now, "critical", "unreconciled_position",
             "Positions do not reconcile after the close",
             ", ".join(f"{item.symbol} (journal {item.journal_qty}, broker {item.broker_qty})"
                       for item in mismatches), key=f"unreconciled-close-{day}")
    for order_id, reason in settled.rejected:
        _say(store, notifier, now, "warning", "order_rejected", "Order rejected after acceptance",
             f"{order_id}: {reason}")
    if stand_ins:
        _say(store, notifier, now, "warning", "stand_in_close", "No official close",
             f"{', '.join(stand_ins)} had no official close for {day}; the last known price "
             "was used to book and mark them.", key=f"stand-in-{day}")

    still_open = [row["lot_id"] for row in store.decisions(day)
                  if row["action"] == Action.EXIT.value and row["lot_id"]
                  and (lot := store.get_lot(row["lot_id"])) is not None and lot.is_open]
    opened = [lot for lot in (*lots, *store.closed_lots(since=day)) if lot.entry_date == day]
    closed = [lot for lot in store.closed_lots(since=day) if lot.exit_date == day]
    summary = {
        "status": "pending" if settled.pending else "completed", "session_date": day.isoformat(),
        "opened_lots": len(opened), "closed_lots": len(closed), "unfilled_exits": still_open,
        "pending_orders": list(settled.pending), "problems": list(settled.problems),
        "mismatches": [to_jsonable(item) for item in mismatches],
        "stand_in_closes": list(stand_ins),
        "equity": account.equity if current else None, "risk_mode": mode.value}
    try:
        first = store.list_runs("close")
        since = date.fromisoformat(first[0]["session_date"]) if first else day
        packet_account, packet_book = (account, book) if current else _close_mark(store, day)
        outbox.write_close_packet(
            store, session_date=day, generated_at=now, run_id=run_id, risk_mode=mode,
            account=packet_account, exposure=packet_book, prices=closes, mismatches=mismatches,
            sessions=[item.session_date for item in broker.calendar(since, day)])
    except Exception as exc:  # noqa: BLE001 - observability fails open
        _say(store, notifier, now, "warning", "outbox_failed", "Close packet not written",
             f"{type(exc).__name__}: {exc}")
    _beat(store, mode, now, {"cycle": "reconcile", "session_date": day.isoformat()})
    if settled.pending:
        return summary
    store.finish_run(run_id, "completed", json.dumps(summary))
    notifier.send("warning" if still_open or settled.problems else "info", f"Reconciled {day}",
                  f"{len(opened)} lots opened, {len(closed)} closed, equity "
                  f"{account.equity:,.0f}." + (f" Exits not filled (they stay open and are judged "
                                               f"again next session): {', '.join(still_open)}."
                                               if still_open else "")
                  + (f" Problems: {'; '.join(settled.problems)}" if settled.problems else ""))
    return summary


# --------------------------------------------------------------------------
# Monitor
# --------------------------------------------------------------------------

@_exclusive
def run_monitor(now: datetime, *, broker: Broker, data: MarketData, store: Store,
                notifier: Notifier, config: Config) -> dict[str, Any]:
    """The in-session health pass: risk rules, intraday equity, catastrophe
    exits, rejected orders, reconciliation, heartbeat."""
    session = todays_session(broker, now)
    if session is None or not session.open <= now < session.close:
        return {"status": "not_in_session"}
    day, benchmark = session.session_date, config.evaluation.benchmark
    run = store.start_run("monitor", day, config_fingerprint=config.fingerprint(),
                          code_version=code_version())
    account, mode = _apply_risk(store, notifier, broker, config, day, now)
    held = sorted({lot.symbol for lot in store.open_lots()})
    bars = data.session_bars(sorted({*held, benchmark}), session, now)
    prices = {symbol: bar.last for symbol, bar in bars.items()}

    def book_intraday_fills() -> None:
        execution.settle(day, broker=broker, store=store, official_closes=prices,
                         benchmark_symbol=benchmark, now=now,
                         only_kinds=execution.INTRADAY_KINDS)

    # Intraday exits that filled since the last pass become lot changes first,
    # so no lot can be sent to the exit twice.
    book_intraday_fills()
    lots = store.open_lots()
    store.record_equity(now, day, "intraday", account, exposure(lots, prices, account.equity))

    rejected = _find_rejected_orders(broker, store, notifier, now, day)
    # Reconcile before any exit: a lot in a symbol that does not reconcile is
    # never exited automatically, because its exit could open a position.
    mismatches = execution.reconcile_positions(store, broker, include_unsettled=True, since=day)
    _report_mismatch_changes(store, notifier, now, day, mismatches)
    untrusted = {item.symbol for item in mismatches}
    exits = _catastrophe_exits(now, session, run["run_id"],
                               [lot for lot in lots if lot.symbol not in untrusted], prices, mode,
                               broker=broker, store=store, notifier=notifier, config=config)
    if exits:
        book_intraday_fills()
    _warn_about_large_moves(data, store, notifier, now, day, held, prices)
    summary = {"status": "completed", "session_date": day.isoformat(), "risk_mode": mode.value,
               "equity": account.equity, "catastrophe_exits": exits, "rejected": rejected,
               "mismatches": [to_jsonable(item) for item in mismatches]}
    _beat(store, mode, now, {"cycle": "monitor", "session_date": day.isoformat(),
                             "equity": account.equity})
    store.finish_run(run["run_id"], "completed", json.dumps(summary))
    return summary


def _report_mismatch_changes(store: Store, notifier: Notifier, now: datetime, day: date,
                             mismatches: Sequence[execution.Mismatch]) -> None:
    """Warn when the set of position breaks changes, and once a session while
    one persists, instead of on every monitor pass."""
    found = [[item.symbol, item.journal_qty, item.broker_qty] for item in mismatches]
    last = store.get_state(_MISMATCH_KEY) or {}
    if last == {"session": day.isoformat(), "mismatches": found}:
        return
    store.set_state(_MISMATCH_KEY, {"session": day.isoformat(), "mismatches": found})
    if mismatches:
        _say(store, notifier, now, "warning", "unreconciled_position", "Positions do not reconcile",
             ", ".join(f"{item.symbol} (journal {item.journal_qty}, broker {item.broker_qty})"
                       for item in mismatches) + ". Lots in these symbols get no catastrophe "
             "exit; use `adopt` after checking the account.")


def _find_rejected_orders(broker: Broker, store: Store, notifier: Notifier, now: datetime,
                          day: date) -> list[str]:
    """Orders the broker accepted and then rejected.  Each is reported once:
    the journal row takes the new status."""
    found = []
    for row in store.orders(day, open_only=True):
        order = broker.get_order(row["client_order_id"])
        if order is not None and order.status == "rejected":
            store.update_order(order)
            found.append(order.client_order_id)
            _say(store, notifier, now, "warning", "order_rejected",
                 "Order rejected after acceptance",
                 f"{order.client_order_id}: {order.reject_reason or 'no reason given'}")
    return found


def _catastrophe_exits(now: datetime, session: SessionDay, run_id: str, lots: Sequence[Lot],
                       prices: Mapping[str, float], mode: RiskMode, *, broker: Broker,
                       store: Store, notifier: Notifier, config: Config) -> list[str]:
    """Market day orders for lots that have moved against their entry by the
    group's threshold.  Never when killed, never near the open or the close
    run, never in a symbol that already has a working order."""
    lead = timedelta(minutes=config.execution.decision_minutes_before_close)
    in_window = session.open + CAT_MARGIN <= now <= session.close - lead - CAT_MARGIN
    if not risk.orders_allowed(mode) or not in_window or not lots:
        return []
    instruments = _instruments(broker, store, config, session.session_date)
    hits = risk.catastrophe_exits(lots, prices, instruments, config.risk)
    busy = {order.symbol for order in broker.open_orders()}
    due = [lot for lot, _ in hits if lot.symbol not in busy]
    if not due:
        return []
    sent = execution.submit_exits(due, kind=execution.CAT_KIND, reason="catastrophe_exit",
                                  broker=broker, store=store, run_id=run_id, session=session,
                                  now=now, prices=prices)
    moves = {lot.lot_id: move for lot, move in hits}
    _say(store, notifier, now, "critical", "catastrophe_exit", "Catastrophe exit",
         "; ".join(f"{lot.symbol} {lot.side.value} {lot.qty} is {moves[lot.lot_id] * 100:.1f}% "
                   "against its entry" for lot in due)
         + ". Orders: " + ", ".join(f"{order_id} {status}" + (f" ({reason})" if reason else "")
                                    for order_id, status, reason in sent))
    return [order_id for order_id, _, _ in sent]


def _warn_about_large_moves(data: MarketData, store: Store, notifier: Notifier, now: datetime,
                            day: date, held: Sequence[str], prices: Mapping[str, float]) -> None:
    if not held:
        return
    history = data.daily_bars(held, day - timedelta(days=10), day - timedelta(days=1))
    for symbol in held:
        frame, price = history.get(symbol), prices.get(symbol)
        if frame is None or not len(frame) or not price:
            continue
        move = price / float(frame["close"].iloc[-1]) - 1.0
        if abs(move) > CORPORATE_ACTION_MOVE:
            _say(store, notifier, now, "warning", "large_move", f"{symbol} moved {move:+.0%}",
                 "Possible corporate action; the paper simulator does not process them, so the "
                 "position size at the broker may no longer match adjusted prices.",
                 key=f"large-move-{symbol}-{day}")


# --------------------------------------------------------------------------
# The service loop
# --------------------------------------------------------------------------

def tick(now: datetime, state: dict[str, Any], *, broker: Broker, data: MarketData,
         store: Store, notifier: Notifier, config: Config) -> list[str]:
    """One step of the service loop.  ``state`` is the loop's memory between
    steps (an empty dict to start with); everything that must survive a
    restart is in the journal.  Returns what it did, for the log and tests."""
    deps = {"broker": broker, "data": data, "store": store, "notifier": notifier,
            "config": config}
    done: list[str] = []

    def cycle(name: str, call: Callable[[], dict[str, Any]]) -> str:
        """Run one cycle; a failure is journalled and alerted, never raised."""
        try:
            status = call().get("status", "")
        except LockBusy as exc:             # a manual command is at work; try again later
            log.info("%s cycle skipped: %s", name, exc)
            status = "busy"
        except Exception as exc:  # noqa: BLE001 - the loop must keep running
            _log_failure(f"{name} cycle", exc)
            _say(store, notifier, now, "critical", "cycle_failed", f"{name} cycle failed",
                 f"{type(exc).__name__}: {exc}", key=f"cycle-{name}")
            store.write_heartbeat("error", {"cycle": name, "error": str(exc)}, now)
            state["heartbeat_at"] = now
            status = "error"
        done.append(f"{name}:{status}")
        return status

    day = now.astimezone(NEW_YORK).date()
    if state.get("day") != day:                 # first step of a (New York) day, or a restart
        state.clear()
        state.update(day=day, session=todays_session(broker, now))
    if state.get("caught_up") != day:           # until the start-up work has once succeeded
        _check_clock(broker, store, notifier, now)
        _catch_up(now, day, cycle, deps)
        state["caught_up"] = day
    session: SessionDay | None = state["session"]
    ex, schedule = config.execution, config.schedule

    if session is not None and session.open <= now < session.close:
        last = state.get("monitor_at")
        if last is None or (now - last).total_seconds() >= schedule.monitor_interval_seconds:
            state["monitor_at"] = state["heartbeat_at"] = now
            cycle("monitor", lambda: run_monitor(now, **deps))
        lead = (ex.decision_minutes_before_close if ex.style == "moc"
                else ex.limit_minutes_before_close)
        tried = state.get("close_at")
        if (now >= session.close - timedelta(minutes=lead) and not state.get("close_over")
                and (tried is None or now - tried >= CLOSE_RETRY)
                and not _completed(store, "close", day)):
            state["close_at"] = now
            if cycle("close", lambda: run_close(now, **deps)) == "too_late":
                state["close_over"] = True
    elif session is not None and now >= session.close:
        if not state.get("close_over") and not _completed(store, "close", day):
            state["close_over"] = True
            _alert_missed_close(store, notifier, now, day)
        due = session.close + timedelta(minutes=ex.reconcile_minutes_after_close)
        last = state.get("reconcile_at")
        if (now >= due and not state.get("reconcile_over") and (
                last is None or now - last >= RECONCILE_RETRY)
                and not _completed(store, "reconcile", day)):
            state["reconcile_at"] = now
            status = cycle("reconcile", lambda: run_reconcile(now, **deps))
            if status != "completed" and now >= session.close + RECONCILE_GIVE_UP:
                state["reconcile_over"] = True
                _say(store, notifier, now, "critical", "reconcile_incomplete",
                     "Session not reconciled",
                     f"{day} is still not reconciled 60 minutes after the close (last status: "
                     f"{status}). Run `run-reconcile` after checking the account.")

    beat = state.get("heartbeat_at")
    if beat is None or (now - beat).total_seconds() >= schedule.heartbeat_stale_seconds / 3:
        state["heartbeat_at"] = now
        _beat(store, risk.current_mode(store, day), now, {"cycle": "idle"})
        done.append("heartbeat")
    return done


def _check_clock(broker: Broker, store: Store, notifier: Notifier, now: datetime) -> None:
    """Warn when this machine and the broker disagree about the time.  An
    unreadable broker clock is only logged: it must not hold up the day."""
    try:
        drift = abs((broker.clock().now - now).total_seconds())
    except BrokerError as exc:
        log.warning("clock drift not checked: %s", exc)
        return
    if drift > 30:
        _say(store, notifier, now, "warning", "clock_drift", "Clock drift",
             f"This machine and the broker disagree about the time by {drift:.0f} s.")


def _catch_up(now: datetime, day: date, cycle: Callable[[str, Callable[[], dict]], str],
              deps: Mapping[str, Any]) -> None:
    """Start-up work for the last ten days: reconcile every session that has
    orders or a close run but no completed reconcile, and alert once for every
    session since the first close run that has no completed close run."""
    store: Store = deps["store"]
    first = store.list_runs("close")
    for earlier in deps["broker"].calendar(day - timedelta(days=10), day - timedelta(days=1)):
        past = earlier.session_date
        if (store.get_run("close", past) or store.orders(past)) \
                and not _completed(store, "reconcile", past):
            cycle("catch_up_reconcile",
                  lambda past=past: run_reconcile(now, session_date=past, **deps))
        if first and past.isoformat() >= first[0]["session_date"] \
                and not _completed(store, "close", past):
            _alert_missed_close(store, deps["notifier"], now, past)


def _alert_missed_close(store: Store, notifier: Notifier, now: datetime, day: date,
                        body: str = "") -> None:
    """One critical alert per session without a completed close run, however
    often the service restarts."""
    alerted = store.get_state(_MISSED_KEY) or []
    if day.isoformat() in alerted:
        return
    store.set_state(_MISSED_KEY, [*alerted, day.isoformat()][-30:])
    _say(store, notifier, now, "critical", "missed_close_run", "Missed close run",
         body or f"No close run completed for {day}; the session is over and nothing more is "
         "sent for it.", key=f"missed-close-{day}")


def serve(*, broker: Broker, data: MarketData, store: Store, notifier: Notifier, config: Config,
          clock: Callable[[], datetime] = lambda: datetime.now(UTC),
          sleep: Callable[[float], None] = time_module.sleep,
          stop: threading.Event | None = None, step_seconds: float = 15.0) -> None:
    """Run ``tick`` until SIGTERM or SIGINT.  Stopping changes nothing in the
    journal: the risk mode and every open order stay as they are."""
    stop = stop or threading.Event()
    previous = {}
    for number in (signal.SIGTERM, signal.SIGINT):
        try:
            previous[number] = signal.signal(number, lambda *_: stop.set())
        except ValueError:                      # not the main thread: the caller owns ``stop``
            pass
    state: dict[str, Any] = {}
    store.log_event("info", "serve_started", "The service loop started.", ts=clock())
    try:
        while not stop.is_set():
            now = clock()
            try:
                done = tick(now, state, broker=broker, data=data, store=store,
                            notifier=notifier, config=config)
                if done:
                    log.info("%s %s", now.astimezone(NEW_YORK).strftime("%H:%M:%S"),
                             ", ".join(done))
            except Exception as exc:  # noqa: BLE001 - journal, alert, keep going
                _log_failure("service step", exc)
                _say(store, notifier, now, "critical", "tick_failed", "Service step failed",
                     f"{type(exc).__name__}: {exc}", key="tick-failed")
            sleep(step_seconds)
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        store.log_event("info", "serve_stopped", "The service loop stopped.", ts=clock())


# --------------------------------------------------------------------------
# Replay
# --------------------------------------------------------------------------

def replay(config: Config, bars: Mapping[str, pd.DataFrame], *, start: date, end: date,
           store_dir: Path | str, initial_equity: float = 100_000.0) -> dict[str, Any]:
    """Run the live close and reconcile cycles over history in the simulator.

    For every session in [start, end] the clock is set to the decision time
    and ``run_close`` runs, then to the reconcile time and ``run_reconcile``
    runs.  The journal is left in ``store_dir``.  This is the end-to-end check
    that the code that trades reproduces the backtest.
    """
    world = SimWorld(bars, initial_cash=initial_equity,
                     calendar_symbol=config.evaluation.benchmark)
    broker, data, notifier = SimBroker(world), SimMarketData(world), NullNotifier()
    ex = config.execution
    lead = ex.decision_minutes_before_close if ex.style == "moc" else ex.limit_minutes_before_close
    statuses: dict[str, int] = {}
    with Store(store_dir, clock=lambda: world.now) as store:
        deps = {"broker": broker, "data": data, "store": store, "notifier": notifier,
                "config": config}
        sessions = [item for item in world.sessions if start <= item.session_date <= end]
        for session in sessions:
            for moment, cycle in ((session.close - timedelta(minutes=lead), run_close), (
                    session.close + timedelta(minutes=ex.reconcile_minutes_after_close),
                    run_reconcile)):
                world.set_time(moment)
                status = f"{cycle.__name__}:{cycle(moment, **deps)['status']}"
                statuses[status] = statuses.get(status, 0) + 1
        return {"sessions": len(sessions), "statuses": statuses,
                "trades": [outbox.trade_row(lot) for lot in store.closed_lots()],
                "open_lots": store.open_lots(), "final_equity": world.equity(),
                "runtime_dir": str(store.runtime_dir)}
