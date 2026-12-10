"""Execution: from a ``BookPlan`` to broker orders, and from fills to lots.

Three rules shape everything here.

* Write first, then send.  Every order is journalled as an intent before it
  is submitted, under a deterministic client order id, so a crash or a retry
  can never send it twice: the next attempt finds the intent and asks the
  broker what became of it.
* A market-on-close order is only ever built inside the window in which
  Alpaca routes it to today's close (session open up to the cutoff before the
  calendar close).  Outside it, or once the account has refused one this
  session, the order is a marketable limit day order instead.
* Lots change in exactly one place, ``settle``, and each order's lot changes
  commit in the same transaction as its settled marker.  Settling twice
  therefore changes nothing.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Collection, Mapping, Sequence

from .alpaca import OWN_ORDER_PREFIX, BrokerError, BrokerRejected, NotSent
from .config import ExecutionConfig
from .interfaces import Broker, Notifier
from .models import (Action, BookPlan, BrokerOrder, Decision, FillAllocation, Lot, OrderIntent,
                     OrderRequest, Quote, SessionDay, Side)
from .portfolio import allocate_cross, allocate_fill
from .store import INTENT_STATUS, Store, StoreError

CLOSE_KIND, CAT_KIND, FLAT_KIND, SMOKE_KIND = "close", "cat", "flat", "smoke"
INTRADAY_KINDS = (CAT_KIND, FLAT_KIND)       # market day orders, settled as soon as they fill
MOC_UNSUPPORTED_KEY = "moc_unsupported"
SMOKE_ORDERS_KEY = "smoke_orders"             # client ids of `paper-smoke` orders not yet flat
_MAX_RETRY = 3                                # at most this many re-sends of one order a session
# Words by which a refusal names the order type or time in force rather than the
# order itself (buying power, shortability, a wash trade and so on).
_CLS_REFUSAL = re.compile(r"\bcls\b|time.in.force|market.on.close|\bmoc\b|auction", re.IGNORECASE)
# The documented refusals that are about the order itself, which a limit order
# for the same shares would only meet again.  Alpaca does not document how it
# words a refusal of cls, so any other refusal of a cls exit is retried as a limit.
_ORDER_REFUSAL = re.compile(r"buying.power|wash.trade|short|borrow|insufficient.qty|fractional"
                            r"|client.order.id|tradable", re.IGNORECASE)


class ExecutionError(RuntimeError):
    """An order was asked for at a moment when none may be sent."""


def client_order_id(session_date: date, kind: str, symbol: str, side: str, retry: int = 0) -> str:
    """``bk-<YYYYMMDD>-<kind>-<SYMBOL>-<b|s>``, plus ``-r<n>`` for a re-send.
    A dot in a share-class symbol (BRK.B) becomes an underscore, because the
    characters Alpaca accepts in a client order id are not documented."""
    base = f"{OWN_ORDER_PREFIX}{session_date:%Y%m%d}-{kind}-{symbol.replace('.', '_')}-{side[0]}"
    return f"{base}-r{retry}" if retry else base


def order_kind(order_id: str) -> str:
    """The kind segment of one of the book's own order ids ("" for a foreign id)."""
    parts = order_id.split("-")
    return parts[2] if order_id.startswith(OWN_ORDER_PREFIX) and len(parts) >= 5 else ""


def in_cls_window(now: datetime, session: SessionDay, config: ExecutionConfig) -> bool:
    """True while a market-on-close order sent now reaches today's close.
    Alpaca rejects cls orders from the cutoff until 19:00 and queues later
    ones for the next day's close, so nothing outside this window is safe."""
    cutoff = session.close - timedelta(minutes=config.moc_cutoff_minutes_before_close)
    return session.open <= now < cutoff


def refuses_cls(reason: str) -> bool:
    """True when a rejection is about the cls time in force itself, the only
    refusal that a limit day order for the same shares can get round."""
    return bool(_CLS_REFUSAL.search(reason or ""))


def names_order(reason: str) -> bool:
    """True when a rejection is one of the documented refusals of the order
    itself (buying power, shortability, a wash trade, the quantity held)."""
    return bool(_ORDER_REFUSAL.search(reason or ""))


def moc_unsupported(store: Store, session_date: date) -> bool:
    """True once the account has refused a market-on-close order this session."""
    flag = store.get_state(MOC_UNSUPPORTED_KEY) or {}
    return flag.get("session") == session_date.isoformat()


def flag_moc_unsupported(store: Store, session_date: date, reason: str,
                         notifier: Notifier) -> None:
    """Remember the refusal for the rest of the session and alert once."""
    if moc_unsupported(store, session_date):
        return
    store.set_state(MOC_UNSUPPORTED_KEY, {"session": session_date.isoformat(), "reason": reason})
    message = (f"The account refused a market-on-close order ({reason}). Marketable limit day "
               "orders are used for the rest of this session.")
    store.log_event("warning", "moc_unsupported", message)
    notifier.send("warning", "Market-on-close order refused", message,
                  key=f"moc-unsupported-{session_date}")


def marketable_limit(side: str, quote: Quote | None, ref_price: float,
                     offset_bps: float) -> float:
    """Limit price that crosses the quote by ``offset_bps``, in whole cents.

    Rounding goes in the passive direction (down for a buy, up for a sell)
    unless that would stop the order crossing, in which case it goes to the
    first cent that does.  Without a usable two-sided quote the reference
    price stands in, with twice the offset.
    """
    usable = quote is not None and quote.bid > 0 and quote.ask >= quote.bid
    offset = offset_bps / 1e4 * (1 if usable else 2)
    if side == "buy":
        touch = quote.ask if usable else ref_price
        cents = math.floor(touch * (1 + offset) * 100 + 1e-9)
        if cents < touch * 100 - 1e-9:
            cents = math.ceil(touch * 100 - 1e-9)
    else:
        touch = quote.bid if usable else ref_price
        cents = math.ceil(touch * (1 - offset) * 100 - 1e-9)
        if cents > touch * 100 + 1e-9:
            cents = math.floor(touch * 100 + 1e-9)
    return max(cents, 1) / 100


# --------------------------------------------------------------------------
# Submission
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class SubmitResult:
    order_ids: dict[str, str]                   # symbol -> id of the order that stands for it
    accepted: tuple[str, ...]                   # client ids the broker holds
    rejected: tuple[tuple[str, str], ...]       # (client id, reason)
    unknown: tuple[str, ...]                    # journalled; the broker's answer is not known
    not_sent: tuple[str, ...]                   # symbols cut off by max_orders_per_run
    moc_fallback: bool                          # a cls order was replaced by a limit order


def _request_from_row(row: Mapping) -> OrderRequest:
    return OrderRequest(row["client_order_id"], row["symbol"], row["side"], int(row["qty"]),
                        row["type"], row["time_in_force"], row["limit_price"])


def close_order_ids(session_date: date, symbol: str, side: str) -> list[str]:
    """Every id the close run may use for one symbol and side in a session:
    the base id, then the re-sends ``-r1`` to ``-r3``.  The last one journalled
    is the one that stands for the symbol."""
    return [client_order_id(session_date, CLOSE_KIND, symbol, side, retry)
            for retry in range(_MAX_RETRY + 1)]


def _shape(qty: int, parts: Sequence[Decision]) -> tuple:
    """What makes two orders of one symbol and side the same order."""
    return qty, sorted((part.action.value, part.sleeve, part.lot_id or "", part.qty)
                       for part in parts)


def has_exit(intent: OrderIntent) -> bool:
    """True when the order closes at least one lot."""
    return any(part.action is Action.EXIT for part in intent.parts)


_UNKNOWN_EVENT = "order_unknown"


def _unanswered_ids(store: Store) -> set[str]:
    return {(row["detail"] or {}).get("client_order_id", "")
            for row in store.events(min_level="warning") if row["kind"] == _UNKNOWN_EVENT}


def note_unanswered(store: Store, order_id: str, error: BrokerError) -> None:
    """Journal that a submission of ``order_id`` got no answer.  From then on
    the order may still reach the broker: its id is never given up for
    another, and nothing else is sent in its symbol, until the broker shows
    the order or the session is over (``settle`` after the close)."""
    store.log_event("warning", _UNKNOWN_EVENT,
                    f"{order_id}: no answer from the broker ({error}); the intent stays open and "
                    "is resolved by its id later", detail={"client_order_id": order_id})


def unknown_outcome(store: Store, order_id: str) -> bool:
    """True when a submission of ``order_id`` went unanswered (``note_unanswered``)."""
    return order_id in _unanswered_ids(store)


def unanswered(store: Store, session_date: date, symbol: str | None = None) -> list[dict]:
    """The session's order rows, of any kind and side, that are still open
    intents after an unanswered submission: each may still reach the broker."""
    tainted = _unanswered_ids(store)
    return [row for row in store.orders(session_date)
            if row["status"] == INTENT_STATUS and not row["settled_at"]
            and row["client_order_id"] in tainted and symbol in (None, row["symbol"])]


class _Desk:
    """One submission pass: the collaborators plus the tallies of what happened."""

    def __init__(self, *, broker: Broker, store: Store, run_id: str, session: SessionDay,
                 now: datetime, quotes: Mapping[str, Quote], config: ExecutionConfig,
                 notifier: Notifier) -> None:
        self.broker, self.store, self.run_id, self.session = broker, store, run_id, session
        self.now, self.quotes, self.config, self.notifier = now, quotes, config, notifier
        self.day = session.session_date
        self.rows = {row["client_order_id"]: row for row in store.orders(self.day)}
        # max_orders_per_run counts symbols: a cls order and its -r1 replacement are one.
        self.symbols = {row["symbol"] for key, row in self.rows.items()
                        if order_kind(key) == CLOSE_KIND}
        self.order_ids: dict[str, str] = {}
        self.accepted: list[str] = []
        self.rejected: list[tuple[str, str]] = []
        self.unknown: list[str] = []
        self.not_sent: list[str] = []
        self.moc_fallback = False
        self.clock_failed = False
        # What an earlier pass of this run already journalled and reported:
        # the broker's answers, and the submissions that went unanswered.
        # They are counted again but never journalled or alerted again.
        self.answered_before = {key for key, row in self.rows.items()
                                if row["status"] != INTENT_STATUS}
        self.silent_before = _unanswered_ids(store)

    def broker_window(self) -> bool | None:
        """Whether the broker's clock, read now, is inside the cls window;
        None when the clock cannot be read (one retry), which is alerted once."""
        for _ in range(2):
            try:
                return in_cls_window(self.broker.clock().now, self.session, self.config)
            except BrokerError as exc:
                error = exc
        if not self.clock_failed:
            self.clock_failed = True
            message = (f"The broker's clock could not be read during the close run ({error}). "
                       "The cls window was judged on this machine's clock instead.")
            self.store.log_event("warning", "broker_clock", message)
            self.notifier.send("warning", "Broker clock unreadable", message,
                               key=f"broker-clock-{self.day}")
        return None

    def cls_window_open(self) -> bool:
        """Judged on the broker's clock at the moment of asking, not at the
        start of the run: a slow run must not send cls after the cutoff.  When
        that clock cannot be read the local clock, already checked, decides:
        the broker adapter checks its own clock again before it sends."""
        if not in_cls_window(self.now, self.session, self.config):
            return False
        return self.broker_window() is not False

    def use_cls(self) -> bool:
        return (self.config.style == "moc" and not moc_unsupported(self.store, self.day)
                and self.cls_window_open())

    def build(self, intent: OrderIntent, order_id: str, cls: bool) -> OrderRequest:
        if cls:
            return OrderRequest(order_id, intent.symbol, intent.side, intent.qty, "market", "cls")
        price = marketable_limit(intent.side, self.quotes.get(intent.symbol), intent.ref_price,
                                 self.config.limit_offset_bps)
        return OrderRequest(order_id, intent.symbol, intent.side, intent.qty, "limit", "day", price)

    def journal(self, intent: OrderIntent, request: OrderRequest) -> None:
        self.store.record_order_intent(self.run_id, self.day, request, ref_price=intent.ref_price,
                                       quote=self.quotes.get(intent.symbol), parts=intent.parts)
        self.rows = {row["client_order_id"]: row for row in self.store.orders(self.day)}
        self.symbols.add(intent.symbol)

    def place(self, intent: OrderIntent) -> None:
        """Send the order of one symbol, or pick up where an earlier attempt
        of this run left it."""
        ids = close_order_ids(self.day, intent.symbol, intent.side)
        taken = [key for key in ids if key in self.rows]
        request: OrderRequest | None
        if not taken:
            if len(self.symbols) >= self.config.max_orders_per_run:
                self.not_sent.append(intent.symbol)
                return
            request = self.build(intent, ids[0], self.use_cls())
            self.journal(intent, request)
        else:
            row = self.rows[taken[-1]]
            request = _request_from_row(row)
            self.order_ids[intent.symbol] = request.client_order_id
            if row["status"] != INTENT_STATUS:          # the broker answered on an earlier attempt
                self.note(request.client_order_id, row["status"], row["reject_reason"])
                return
            known = self.broker.get_order(request.client_order_id)
            if known is not None:                       # sent before the crash; never re-send
                self.store.update_order(known)
                self.note(known.client_order_id, known.status, known.reject_reason)
                return
            if _shape(request.qty, self.store.order_parts(request.client_order_id)) != _shape(
                    intent.qty, intent.parts):
                # Netted again on resume: an id is never reused for other shares.
                # A limit order that replaced a cls order stays a limit order.
                request = self.replace(intent, request, "canceled",
                                       "superseded on resume by an order netted again",
                                       cls=request.time_in_force == "cls" and self.use_cls())
            elif request.time_in_force == "cls" and not self.use_cls():
                request = self.replace(intent, request, "canceled",
                                       "never sent: the cls window closed before submission")
        if request is not None:
            self.send(intent, request)

    def send(self, intent: OrderIntent, request: OrderRequest) -> None:
        self.order_ids[intent.symbol] = request.client_order_id
        try:
            order = self.broker.submit(request)
        except BrokerRejected as exc:
            # The retired cls order is a fallback, not a rejection.
            if request.time_in_force == "cls" and self.retry_as_limit(intent, exc.reason):
                retry = self.replace(intent, request, "rejected", exc.reason)
                if retry is not None:
                    self.send(intent, retry)
                return
            self.store.mark_order(request.client_order_id, "rejected", reject_reason=exc.reason)
            self.note(request.client_order_id, "rejected", exc.reason)
            return
        except NotSent:                                 # nothing posted: the same id is tried again
            self.unknown.append(request.client_order_id)
            return
        except BrokerError as exc:                      # outcome unknown: the intent stays open
            self.unknown.append(request.client_order_id)
            note_unanswered(self.store, request.client_order_id, exc)
            return
        self.store.update_order(order)
        self.note(order.client_order_id, order.status, order.reject_reason)

    def retry_as_limit(self, intent: OrderIntent, reason: str) -> bool:
        """Whether a refused cls order is worth a limit order for the same
        shares: a refusal of cls itself, one met after the cutoff (on a clock
        that was read), and for an exit any refusal that is not one of the
        documented refusals of the order itself.  Others would only be repeated."""
        if refuses_cls(reason):
            if self.broker_window():
                flag_moc_unsupported(self.store, self.day, reason, self.notifier)
            return True
        if self.broker_window() is False:
            return True
        return has_exit(intent) and not names_order(reason)

    def replace(self, intent: OrderIntent, request: OrderRequest, status: str, reason: str, *,
                cls: bool = False) -> OrderRequest | None:
        """Retire an order that cannot stand and journal the one that replaces
        it under the next free retry id (``-r1`` and so on).  The retired order
        is marked settled at once: its decisions are booked through the
        replacement.  None, with the order counted as rejected, when the
        session's retry ids are used up.  None, with the order still unknown,
        when a submission of it went unanswered: it may yet reach the broker,
        so it is neither retired nor settled; ``settle`` resolves it later."""
        if unknown_outcome(self.store, request.client_order_id):
            self.unknown.append(request.client_order_id)
            return None
        free = [key for key in close_order_ids(self.day, intent.symbol, intent.side)
                if key not in self.rows]
        if not free:
            self.note(request.client_order_id, "rejected",
                      f"{reason}; no retry id left for this session")
            return None
        retry = self.build(intent, free[0], cls=cls)
        with self.store.transaction():
            self.store.mark_order(request.client_order_id, status, reject_reason=reason)
            self.store.mark_settled(request.client_order_id)
            self.journal(intent, retry)
        self.moc_fallback = self.moc_fallback or request.time_in_force != retry.time_in_force
        return retry

    def resolve_unknown(self, intents: Sequence[OrderIntent]) -> None:
        """Ask the broker once more about every unanswered submission of this
        pass and send it again (same id, so at most once) while it is unknown."""
        unknown, self.unknown = set(self.unknown), []
        for intent in intents:
            if self.order_ids.get(intent.symbol) in unknown:
                self.place(intent)

    def note(self, order_id: str, status: str, reason: str) -> None:
        if status == "rejected":
            self.rejected.append((order_id, reason))
            if order_id not in self.answered_before:
                self.store.log_event("warning", "order_rejected", f"{order_id} rejected: {reason}")
        else:
            self.accepted.append(order_id)

    def new_rejections(self) -> dict[str, str]:
        """Rejections first learned in this pass."""
        return {order_id: reason for order_id, reason in self.rejected
                if order_id not in self.answered_before}

    def new_silences(self) -> list[str]:
        """Ids left unknown in this pass that no earlier pass reported."""
        return [order_id for order_id in dict.fromkeys(self.unknown)
                if order_id not in self.silent_before]


def submit_plan(plan: BookPlan, *, broker: Broker, store: Store, run_id: str,
                session: SessionDay, now: datetime, quotes: Mapping[str, Quote],
                execution_config: ExecutionConfig, notifier: Notifier) -> SubmitResult:
    """Journal and send the plan's orders, exits before entries.

    A rejection never stops the other orders; all rejections of the run go
    into one alert.  ``max_orders_per_run`` is a hard stop.  Calling this
    again for the same run is safe: orders the broker already holds are
    fetched by their id, never sent again.
    """
    if not session.open <= now < session.close:
        raise ExecutionError("orders are only sent while the session is open")
    desk = _Desk(broker=broker, store=store, run_id=run_id, session=session, now=now,
                 quotes=quotes, config=execution_config, notifier=notifier)
    exits_first = sorted(plan.orders, key=lambda order: (not has_exit(order), order.symbol))
    for intent in exits_first:
        desk.place(intent)
    if desk.unknown:
        desk.resolve_unknown(exits_first)
    if desk.not_sent:
        message = (f"{len(desk.not_sent)} order(s) were not sent because the run reached "
                   f"max_orders_per_run = {execution_config.max_orders_per_run}: "
                   + ", ".join(desk.not_sent))
        store.log_event("critical", "order_cap", message)
        notifier.send("critical", "Order cap reached", message)
    lines = [f"{order_id}: {reason}" for order_id, reason in desk.new_rejections().items()]
    lines += [f"{order_id}: no answer from the broker, or not sent yet; asked again by its id"
              for order_id in desk.new_silences()]
    if lines:
        notifier.send("warning", f"{len(lines)} order(s) rejected or unanswered", "\n".join(lines))
    _alert_lost_exits(plan, desk, store, notifier)
    return SubmitResult(desk.order_ids, tuple(desk.accepted), tuple(desk.rejected),
                        tuple(desk.unknown), tuple(desk.not_sent), desk.moc_fallback)


def _alert_lost_exits(plan: BookPlan, desk: _Desk, store: Store, notifier: Notifier) -> None:
    """One critical alert, naming the lots, for every exit that ends the pass
    rejected, unanswered or cut by the order cap: the lot stays open.  An
    outcome an earlier pass of the run already reported is not repeated."""
    failed = desk.new_rejections() | {order_id: "no answer from the broker yet"
                                      for order_id in desk.new_silences()}
    lost: list[str] = []
    for intent in plan.orders:
        lots = [part.lot_id or "" for part in intent.parts if part.action is Action.EXIT]
        reason = ("not sent: order cap" if intent.symbol in desk.not_sent
                  else failed.get(desk.order_ids.get(intent.symbol, "")))
        if lots and reason:
            lost.append(f"{', '.join(lots)} ({intent.symbol}: {reason})")
    if lost:
        message = ("Exits that did not reach the broker this pass; the lots stay open: "
                   + "; ".join(lost) + ".")
        store.log_event("critical", "exit_not_sent", message)
        notifier.send("critical", "Exit not sent", message,
                      key=f"exit-not-sent-{plan.session_date}-{len(lost)}-{lost[0]}")


def submit_exits(lots: Sequence[Lot], *, kind: str, reason: str, broker: Broker, store: Store,
                 run_id: str, session: SessionDay, now: datetime,
                 prices: Mapping[str, float]) -> list[tuple[str, str, str]]:
    """Close ``lots`` with market day orders, one per symbol (the catastrophe
    exit and the operator's flatten).  Returns (client id, status, reject
    reason) per order.  The fills become lot changes in ``settle``."""
    if not session.open <= now < session.close:
        raise ExecutionError("orders are only sent while the session is open")
    day = session.session_date
    journalled = {row["client_order_id"] for row in store.orders(day)}
    held = {symbol: item.qty for symbol, item in broker.positions().items()}
    by_symbol: dict[str, list[Lot]] = {}
    for lot in lots:
        by_symbol.setdefault(lot.symbol, []).append(lot)
    out: list[tuple[str, str, str]] = []
    for symbol, group in sorted(by_symbol.items()):
        side = "sell" if group[0].side is Side.LONG else "buy"
        ids = [client_order_id(day, kind, symbol, side, retry) for retry in range(_MAX_RETRY + 1)]
        order_id = next((item for item in ids if item not in journalled), None)
        waiting = unanswered(store, day, symbol)
        if waiting:
            out.append((waiting[-1]["client_order_id"], "not_sent",
                        f"the earlier order {waiting[-1]['client_order_id']} went unanswered and "
                        "may still reach the broker"))
            continue
        if order_id is None:
            out.append((ids[-1], "not_sent", "retry limit reached for this session"))
            continue
        # Never sell or buy more than the broker holds on the lots' side: an exit
        # must not open a position the other way.
        signed, have = sum(lot.signed_qty for lot in group), held.get(symbol, 0)
        if have * signed <= 0 or abs(have) < abs(signed):
            out.append((order_id, "not_sent", f"the broker holds {have:+d} {symbol}, less than "
                        f"the {signed:+d} of the journal lots"))
            continue
        ref = float(prices.get(symbol) or group[0].entry_price)
        parts = tuple(Decision(lot.sleeve, symbol, Action.EXIT, lot.side, lot.qty, ref, reason,
                               f"Exit {lot.side.value} {lot.qty} {symbol}: {reason}.",
                               lot_id=lot.lot_id) for lot in group)
        request = OrderRequest(order_id, symbol, side, sum(lot.qty for lot in group),
                               "market", "day")
        store.record_order_intent(run_id, day, request, ref_price=ref, parts=parts)
        try:
            order = broker.submit(request)
        except BrokerRejected as exc:
            store.mark_order(order_id, "rejected", reject_reason=exc.reason)
            out.append((order_id, "rejected", exc.reason))
            continue
        except NotSent as exc:
            store.mark_order(order_id, "canceled", reject_reason=str(exc))
            out.append((order_id, "not_sent", str(exc)))
            continue
        except BrokerError as exc:
            note_unanswered(store, order_id, exc)
            out.append((order_id, "unknown", str(exc)))
            continue
        store.update_order(order)
        out.append((order_id, order.status, order.reject_reason))
    return out


# --------------------------------------------------------------------------
# Settlement
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class SettleResult:
    settled: tuple[str, ...]                    # client ids turned into lots in this pass
    pending: tuple[str, ...]                    # still working at the broker
    opened: tuple[Lot, ...]
    closed: tuple[Lot, ...]
    unfilled_exits: tuple[tuple[str, str, int], ...]   # (symbol, lot id, shares still held)
    rejected: tuple[tuple[str, str], ...]       # (client id, reason) found rejected in this pass
    problems: tuple[str, ...]                   # bookings that could not be made


class _Ledger:
    """Applies allocations to the journal's lots and remembers what changed."""

    def __init__(self, store: Store, session_date: date, benchmark_price: float | None) -> None:
        self.store, self.day, self.benchmark = store, session_date, benchmark_price
        self.opened: list[Lot] = []
        self.closed: list[Lot] = []
        self.unfilled: list[tuple[str, str, int]] = []
        self.problems: list[str] = []

    def book(self, parts: Sequence[Decision], allocations: Sequence[FillAllocation],
             order_id: str | None) -> None:
        got = {id(item.decision): item for item in allocations}
        for part in parts:
            item = got.get(id(part))
            if part.action is Action.EXIT:
                done = item.qty if item else 0
                if done:
                    self._close(part, done, item.price, order_id)
                if done < part.qty:
                    self.unfilled.append((part.symbol, part.lot_id or "", part.qty - done))
            elif item is not None and item.qty:
                lot = Lot(Store.new_lot_id(self.day, part.sleeve, part.symbol), part.sleeve,
                          part.symbol, part.side, item.qty, self.day, item.price,
                          benchmark_entry_price=self.benchmark)
                self.store.open_lot(lot, order_id=order_id)
                self.opened.append(lot)

    def _close(self, part: Decision, qty: int, price: float, order_id: str | None) -> None:
        try:
            lot = self.store.get_lot(part.lot_id or "")
            if lot is None or not lot.is_open:
                raise StoreError(f"lot {part.lot_id} is not open")
            self.closed.append(self.store.close_lot(
                lot.lot_id, min(qty, lot.qty), exit_date=self.day, exit_price=price,
                exit_reason=part.reason, benchmark_exit_price=self.benchmark, order_id=order_id))
        except (StoreError, KeyError, ValueError) as exc:
            self.problems.append(f"{part.symbol}: an exit of {qty} shares filled but could not "
                                 f"be booked ({exc})")


def _decision(row: Mapping) -> Decision:
    return Decision(row["sleeve"], row["symbol"], Action(row["action"]), Side(row["side"]),
                    int(row["qty"]), float(row["ref_price"] or 0.0), row["reason"], row["detail"],
                    float(row["strength"] or 0.0), row["lot_id"], dict(row["signal"] or {}))


def settle(session_date: date, *, broker: Broker, store: Store,
           official_closes: Mapping[str, float], benchmark_symbol: str, now: datetime,
           only_kinds: Collection[str] | None = None) -> SettleResult:
    """Turn the session's finished orders into lot changes.

    Orders still working are left for the next pass.  A terminal order is
    booked from its ``filled_qty`` with ``allocate_fill``; shares crossed
    between sleeves change hands at the official close, and every lot records
    the benchmark's close.  Symbols whose decisions net to zero have no order
    and are booked with ``allocate_cross``.  ``only_kinds`` limits the pass to
    those order kinds and skips the crosses (the monitor settles intraday
    exits this way, with current prices standing in for the closes).  Such
    an in-session pass leaves an unanswered intent with no trace at the
    broker pending, because it may still arrive; the pass after the close
    settles it as never having reached the broker.
    """
    ledger = _Ledger(store, session_date, official_closes.get(benchmark_symbol))
    tainted = _unanswered_ids(store) if only_kinds is not None else set()
    settled: list[str] = []
    pending: list[str] = []
    rejected: list[tuple[str, str]] = []
    for row in store.orders(session_date):
        order_id = row["client_order_id"]
        if row["settled_at"] or (only_kinds is not None and order_kind(order_id) not in only_kinds):
            continue
        order = broker.get_order(order_id)
        if order is not None and order.is_open:
            store.update_order(order)
            pending.append(order_id)
            continue
        if order is None and row["status"] == INTENT_STATUS and order_id in tainted:
            pending.append(order_id)
            continue
        close = official_closes.get(row["symbol"])
        parts = store.order_parts(order_id)
        with store.transaction():
            if order is None:
                # No trace at the broker.  An open intent never arrived; a row
                # refused at submission keeps the status it was given then.
                if row["status"] == INTENT_STATUS:
                    store.mark_order(order_id, "canceled",
                                     reject_reason="never reached the broker")
                filled, price = 0, None
            else:
                store.update_order(order, official_close=None if only_kinds else close)
                filled, price = order.filled_qty, order.filled_avg_price
                if order.status == "rejected" and row["status"] != "rejected":
                    rejected.append((order_id, order.reject_reason))
            intent = OrderIntent(row["symbol"], row["side"], int(row["qty"]),
                                 float(row["ref_price"] or 0.0), tuple(parts))
            fill_price = float(price if price else intent.ref_price)
            ledger.book(parts, allocate_fill(intent, filled, fill_price,
                                             float(close if close else fill_price)), order_id)
            store.mark_settled(order_id)
        settled.append(order_id)
    if only_kinds is None:
        _settle_crosses(store, session_date, official_closes, ledger)
    for problem in ledger.problems:
        store.log_event("critical", "settle_problem", problem, ts=now)
    return SettleResult(tuple(settled), tuple(pending), tuple(ledger.opened),
                        tuple(ledger.closed), tuple(ledger.unfilled), tuple(rejected),
                        tuple(ledger.problems))


def _settle_crosses(store: Store, session_date: date, official_closes: Mapping[str, float],
                    ledger: _Ledger) -> None:
    """Book the symbols whose exits and entries net to zero.  They have no
    order row, so the settled marker is a state key written with the lots."""
    by_symbol: dict[str, list[Decision]] = {}
    for row in store.decisions(session_date):
        if row["action"] != Action.SKIP.value and not row["client_order_id"]:
            by_symbol.setdefault(row["symbol"], []).append(_decision(row))
    for symbol, parts in sorted(by_symbol.items()):
        marker = f"cross_settled/{session_date.isoformat()}/{symbol}"
        if store.get_state(marker):
            continue
        price = official_closes.get(symbol)
        try:
            allocations = allocate_cross(parts, float(price or 0.0))
        except ValueError:
            continue            # not a cross: the symbol's order was never sent (order cap)
        if not price:
            ledger.problems.append(f"{symbol}: no closing price for the internal cross; "
                                   "it stays unbooked")
            continue
        with store.transaction():
            ledger.book(parts, allocations, None)
            store.set_state(marker, True)


# --------------------------------------------------------------------------
# Reconciliation
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Mismatch:
    symbol: str
    journal_qty: int
    broker_qty: int


def reconcile_positions(store: Store, broker: Broker, *, include_unsettled: bool = False,
                        since: date | None = None) -> list[Mismatch]:
    """Compare the journal's net position per symbol with the broker's, in
    both directions and for every symbol either side knows, universe or not.

    With ``include_unsettled`` the shares already filled on orders that
    ``settle`` has not booked yet (journalled on or after ``since``) count as
    expected, so a fill waiting for the reconcile run is not reported as a
    break.  Shares held by the operator's ``paper-smoke`` orders (state key
    ``smoke_orders``) always count as expected: they are never lots.
    """
    expected = dict(store.net_positions())
    unbooked = [row["client_order_id"] for row in store.orders(since=since)
                if not row["settled_at"]] if include_unsettled else []
    for order_id in [*unbooked, *(store.get_state(SMOKE_ORDERS_KEY) or [])]:
        order = broker.get_order(order_id)
        if order is not None and order.filled_qty:
            sign = 1 if order.side == "buy" else -1
            expected[order.symbol] = expected.get(order.symbol, 0) + sign * order.filled_qty
    held = {symbol: item.qty for symbol, item in broker.positions().items()}
    return [Mismatch(symbol, expected.get(symbol, 0), held.get(symbol, 0))
            for symbol in sorted(set(expected) | set(held))
            if expected.get(symbol, 0) != held.get(symbol, 0)]


def foreign_orders(broker: Broker) -> list[BrokerOrder]:
    """Working orders that are not the book's.  They are never cancelled or
    changed; the runner keeps out of their symbols and alerts."""
    return [order for order in broker.open_orders()
            if not order.client_order_id.startswith(OWN_ORDER_PREFIX)]
