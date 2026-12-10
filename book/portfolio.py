"""Portfolio planning: from sleeve intents to one net order per symbol.

``plan_book`` is a pure function used unchanged by the backtest, the simulator
replay and the live runner.  Exits always go through.  Entries are funded in
priority order and each one is either accepted (possibly shrunk to fit a cap)
or turned into a skip with one reason code and a sentence an operator can read.

``allocate_fill`` and ``allocate_cross`` attribute what the broker filled (and
what was crossed internally between sleeves) back to the decisions, so the
journal's lots always sum to the broker's net position.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date
from typing import Mapping, Sequence

from .config import PortfolioConfig, SleeveConfig
from .models import (Action, BookPlan, Decision, EntryIntent, Exposure, FillAllocation, Group,
                     Instrument, Lot, OrderIntent, Side, SleeveOutput)

_TOLERANCE = 1e-9            # fraction of equity; absorbs float noise at a cap boundary
_LAST = 10 ** 9              # sort position of a sleeve without a configuration


def _valid(price: float | None) -> bool:
    return price is not None and math.isfinite(price) and price > 0


def _mark(lot: Lot, prices: Mapping[str, float]) -> float:
    """Reference price of a lot's symbol, or its entry price when none is known."""
    price = prices.get(lot.symbol)
    return float(price) if _valid(price) else lot.entry_price


def _pct(fraction: float) -> str:
    return f"{fraction * 100:.1f}%"


def exposure(lots: Sequence[Lot], prices: Mapping[str, float], equity: float) -> Exposure:
    """Long and short market value of the open lots as fractions of equity.

    A symbol without a usable price is valued at the lot's entry price.  With
    non-positive equity the fractions are undefined and come back as NaN.
    """
    if not equity > 0:
        return Exposure(float("nan"), float("nan"))
    totals = {Side.LONG: 0.0, Side.SHORT: 0.0}
    for lot in lots:
        if lot.is_open:
            totals[lot.side] += lot.qty * _mark(lot, prices)
    return Exposure(totals[Side.LONG] / equity, totals[Side.SHORT] / equity)


class _Book:
    """Market value of the book by the dimensions the caps are written in."""

    def __init__(self, instruments: Mapping[str, Instrument]) -> None:
        self.instruments = instruments
        self.symbol: dict[str, float] = defaultdict(float)
        self.group: dict[Group, float] = defaultdict(float)
        self.stock_sector: dict[str, float] = defaultdict(float)
        self.side = {Side.LONG: 0.0, Side.SHORT: 0.0}

    def add(self, symbol: str, side: Side, notional: float) -> None:
        self.symbol[symbol] += notional
        self.side[side] += notional
        item = self.instruments.get(symbol)
        if item is not None:
            self.group[item.group] += notional
            if item.group is Group.STOCK:
                self.stock_sector[item.sector] += notional

    def limits(self, symbol: str, side: Side,
               portfolio: PortfolioConfig) -> list[tuple[str, str, float, float]]:
        """(reason code, plain label, cap fraction, value in use) for an entry."""
        caps, item = portfolio.caps, self.instruments[symbol]
        rows = [("cap_per_symbol", f"exposure to {symbol}", caps.per_symbol_gross,
                 self.symbol[symbol])]
        if item.group is Group.INDEX_ETF:
            rows.append(("cap_index_etf", "index ETF exposure", caps.index_etf_gross,
                         self.group[Group.INDEX_ETF]))
        elif item.group is Group.SECTOR_ETF:
            rows.append(("cap_sector_etf", "sector ETF exposure", caps.sector_etf_gross,
                         self.group[Group.SECTOR_ETF]))
        else:
            rows.append(("cap_stock_sector", f"{item.sector or 'unclassified'} stock exposure",
                         caps.per_stock_sector_gross, self.stock_sector[item.sector]))
        if side is Side.LONG:
            rows.append(("cap_long_gross", "long exposure", caps.long_gross,
                         self.side[Side.LONG]))
        else:
            rows.append(("cap_short_gross", "short exposure", caps.short_gross,
                         self.side[Side.SHORT]))
        rows.append(("cap_gross", "gross exposure", caps.gross,
                     self.side[Side.LONG] + self.side[Side.SHORT]))
        return rows

    def positions(self) -> int:
        return sum(1 for value in self.symbol.values() if value > 0)


def _size(item: Instrument, side: Side, portfolio: PortfolioConfig) -> float:
    sizes = portfolio.sizes
    if item.group is Group.INDEX_ETF:
        return sizes.index_etf
    if item.group is Group.SECTOR_ETF:
        return sizes.sector_etf
    return sizes.stock_long if side is Side.LONG else sizes.stock_short


def _delta(decision: Decision) -> int:
    """Signed share change a decision asks for (buys positive, sells negative)."""
    if decision.action is Action.ENTER_LONG:
        return decision.qty
    if decision.action is Action.ENTER_SHORT:
        return -decision.qty
    if decision.action is Action.EXIT:
        return -decision.side.sign * decision.qty
    return 0


def plan_book(*, session_date: date,
              outputs: Mapping[str, SleeveOutput],
              sleeves: Mapping[str, SleeveConfig],
              open_lots: Sequence[Lot],
              prices: Mapping[str, float],
              instruments: Mapping[str, Instrument],
              equity: float,
              portfolio: PortfolioConfig,
              entries_allowed: bool = True,
              entries_block_reason: str = "",
              blocked_symbols: Mapping[str, str] | None = None,
              spreads_bps: Mapping[str, float] | None = None,
              max_spread_bps: float | None = None,
              buying_power: float | None = None) -> BookPlan:
    """Plan one close run (contract section 5).  The result does not depend on
    the order of the input mappings and sequences."""
    blocked_symbols = blocked_symbols or {}
    spreads_bps = spreads_bps or {}
    lots = {lot.lot_id: lot for lot in open_lots if lot.is_open}

    def rank(name: str) -> tuple[int, str]:
        return (sleeves[name].priority if name in sleeves else _LAST, name)

    # 1. Exits: always, for the whole lot.
    decisions: list[Decision] = []
    exiting: set[str] = set()
    exit_intents = sorted((intent for output in outputs.values() for intent in output.exits),
                          key=lambda item: (rank(item.sleeve), item.symbol, item.lot_id))
    for intent in exit_intents:
        lot = lots.get(intent.lot_id)
        if lot is None or lot.sleeve != intent.sleeve or lot.symbol != intent.symbol:
            decisions.append(Decision(
                intent.sleeve, intent.symbol, Action.SKIP, Side.LONG, 0, 0.0, "lot_not_found",
                f"Skipped: exit asked for lot {intent.lot_id}, which is not an open lot of "
                f"{intent.sleeve} in {intent.symbol}.", lot_id=intent.lot_id,
                signal=intent.signal))
            continue
        if lot.lot_id in exiting:
            continue
        exiting.add(lot.lot_id)
        known = _valid(prices.get(lot.symbol))
        decisions.append(Decision(
            lot.sleeve, lot.symbol, Action.EXIT, lot.side, lot.qty, _mark(lot, prices),
            intent.reason,
            f"Exit {lot.side.value} {lot.qty} {lot.symbol}: {intent.reason}."
            + ("" if known else " No reference price; the entry price stands in."),
            lot_id=lot.lot_id, signal=intent.signal))

    # 2. Sleeve skips pass straight through.
    skips = sorted((skip for output in outputs.values() for skip in output.skips),
                   key=lambda item: (rank(item.sleeve), item.symbol, item.side.value, item.reason))
    for skip in skips:
        price = prices.get(skip.symbol)
        decisions.append(Decision(
            skip.sleeve, skip.symbol, Action.SKIP, skip.side, 0,
            float(price) if _valid(price) else 0.0, skip.reason,
            f"Skipped: {skip.sleeve} saw a {skip.side.value} setup in {skip.symbol} "
            f"but a filter refused it ({skip.reason}).", signal=skip.signal))

    # The book after today's exits, at reference prices.
    book = _Book(instruments)
    net_before: dict[str, int] = defaultdict(int)
    held: set[tuple[str, str]] = set()
    for lot in lots.values():
        net_before[lot.symbol] += lot.signed_qty
        if lot.lot_id not in exiting:
            book.add(lot.symbol, lot.side, lot.qty * _mark(lot, prices))
            held.add((lot.sleeve, lot.symbol))

    # 3. Entries, in funding order.
    entries = sorted((intent for output in outputs.values() for intent in output.entries),
                     key=lambda item: (rank(item.sleeve)[0], -item.strength, item.symbol,
                                       item.sleeve, item.side.value))
    accepted_side: dict[str, Side] = {}
    power_left = buying_power
    for intent in entries:
        price = prices.get(intent.symbol)
        ref = float(price) if _valid(price) else 0.0
        qty, reason, detail = _consider(
            intent, ref, book, held, net_before, accepted_side, power_left,
            sleeves=sleeves, instruments=instruments, equity=equity, portfolio=portfolio,
            entries_allowed=entries_allowed, entries_block_reason=entries_block_reason,
            blocked_symbols=blocked_symbols, spreads_bps=spreads_bps,
            max_spread_bps=max_spread_bps)
        action = Action.SKIP
        if qty:
            action = Action.ENTER_LONG if intent.side is Side.LONG else Action.ENTER_SHORT
            book.add(intent.symbol, intent.side, qty * ref)
            held.add((intent.sleeve, intent.symbol))
            accepted_side[intent.symbol] = intent.side
            if power_left is not None:
                power_left -= qty * ref
        decisions.append(Decision(intent.sleeve, intent.symbol, action, intent.side, qty, ref,
                                  reason, detail, strength=intent.strength, signal=intent.signal))

    # 4. One net order per symbol.
    parts: dict[str, list[Decision]] = defaultdict(list)
    for decision in decisions:
        if decision.action is not Action.SKIP:
            parts[decision.symbol].append(decision)
    orders = []
    for symbol in sorted(parts):
        net = sum(_delta(item) for item in parts[symbol])
        if net:
            orders.append(OrderIntent(symbol, "buy" if net > 0 else "sell", abs(net),
                                      parts[symbol][0].ref_price, tuple(parts[symbol])))

    # 5. Exposure before the plan and after it, assuming full fills.
    if equity > 0:
        after = Exposure(book.side[Side.LONG] / equity, book.side[Side.SHORT] / equity)
    else:
        after = Exposure(float("nan"), float("nan"))
    return BookPlan(session_date, tuple(decisions), tuple(orders),
                    exposure(list(lots.values()), prices, equity), after)


def _consider(intent: EntryIntent, ref: float, book: _Book, held: set[tuple[str, str]],
              net_before: Mapping[str, int], accepted_side: Mapping[str, Side],
              power_left: float | None, *, sleeves: Mapping[str, SleeveConfig],
              instruments: Mapping[str, Instrument], equity: float,
              portfolio: PortfolioConfig, entries_allowed: bool, entries_block_reason: str,
              blocked_symbols: Mapping[str, str], spreads_bps: Mapping[str, float],
              max_spread_bps: float | None) -> tuple[int, str, str]:
    """Return (shares, reason code, sentence) for one entry; shares 0 is a skip."""
    symbol, side = intent.symbol, intent.side
    if not entries_allowed:
        return 0, f"entries_blocked:{entries_block_reason}", (
            f"Skipped: new entries are blocked ({entries_block_reason or 'no reason given'}).")
    if symbol in blocked_symbols:
        return 0, f"symbol_blocked:{blocked_symbols[symbol]}", (
            f"Skipped: entries in {symbol} are blocked ({blocked_symbols[symbol]}).")
    if symbol not in instruments:
        return 0, "symbol_blocked:not_in_universe", (
            f"Skipped: {symbol} is not part of the configured universe.")
    if intent.sleeve not in sleeves:
        return 0, "unknown_sleeve", (
            f"Skipped: sleeve {intent.sleeve} has no configuration, so it cannot be sized.")
    if not ref:
        return 0, "no_price", f"Skipped: no usable reference price for {symbol}."
    spread = spreads_bps.get(symbol)
    if max_spread_bps is not None and spread is not None and not spread <= max_spread_bps:
        return 0, "spread_too_wide", (
            f"Skipped: the quoted spread in {symbol} is {spread:.1f} bps against a limit "
            f"of {max_spread_bps:.1f} bps.")
    if (intent.sleeve, symbol) in held:
        return 0, "already_held", f"Skipped: {intent.sleeve} already holds {symbol}."
    opposite = accepted_side.get(symbol, side) is not side
    if opposite or net_before.get(symbol, 0) * side.sign < 0:
        return 0, "opposite_position", (
            f"Skipped: a {side.value} entry in {symbol} would trade against the book's "
            "existing or planned position there.")
    config = sleeves[intent.sleeve]
    fraction = _size(instruments[symbol], side, portfolio) * config.size_multiplier
    target = math.floor(equity * fraction / ref) if equity > 0 else 0
    if target < 1 or target * ref < portfolio.min_order_notional:
        return 0, "below_min_notional", (
            f"Skipped: the target of {max(target, 0)} shares of {symbol} is worth less than "
            f"the minimum order of {portfolio.min_order_notional:.0f}.")
    qty = target
    limits = book.limits(symbol, side, portfolio)
    code, label, cap, used = min(limits, key=lambda row: row[2] * equity - row[3])
    room = cap * equity - used + _TOLERANCE * equity
    if target * ref > room:
        qty = max(math.floor(room / ref), 0)
        if qty * 2 < target or qty * ref < portfolio.min_order_notional:
            return 0, code, (
                f"Skipped: adding {symbol} would take {label} to "
                f"{_pct((used + target * ref) / equity)} against a {_pct(cap)} cap.")
    if book.symbol[symbol] <= 0 and book.positions() >= portfolio.caps.max_positions:
        return 0, "cap_max_positions", (
            f"Skipped: the book already holds {book.positions()} positions, the maximum "
            f"allowed is {portfolio.caps.max_positions}.")
    if power_left is not None and qty * ref > power_left:
        return 0, "insufficient_buying_power", (
            f"Skipped: {qty} shares of {symbol} need {qty * ref:,.0f} of buying power and "
            f"{max(power_left, 0.0):,.0f} is left.")
    verb = "Enter" if qty == target else f"Enter (reduced from {target} shares to fit {label})"
    return qty, intent.reason, (
        f"{verb} {side.value} {qty} {symbol} at about {ref:.2f}, "
        f"{_pct(qty * ref / equity)} of equity: {intent.reason}.")


def allocate_fill(order: OrderIntent, filled_qty: int, fill_price: float,
                  cross_price: float) -> list[FillAllocation]:
    """Attribute a broker fill of ``order`` to its decisions.

    When the symbol has exits and entries, the smaller side is crossed
    internally in full at ``cross_price``; the larger side takes the other half
    of that cross first and then the broker fill, in plan order.  Each decision
    appears at most once, at the quantity-weighted price of its crossed and
    broker-filled shares.  Decisions that received nothing are left out.
    """
    if not 0 <= filled_qty <= order.qty:
        raise ValueError(f"filled_qty {filled_qty} is outside 0..{order.qty} for {order.symbol}")
    sign = 1 if order.side == "buy" else -1
    crossed = sum(item.qty for item in order.parts if _delta(item) * sign < 0)
    if sum(item.qty for item in order.parts if _delta(item) * sign > 0) - crossed != order.qty:
        raise ValueError(f"the parts of the {order.symbol} order do not add up to its quantity")
    cross_left, fill_left = crossed, filled_qty
    out: list[FillAllocation] = []
    for item in order.parts:
        if _delta(item) * sign < 0:
            out.append(FillAllocation(item, item.qty, cross_price))
        elif _delta(item):
            from_cross = min(item.qty, cross_left)
            from_fill = min(item.qty - from_cross, fill_left)
            cross_left -= from_cross
            fill_left -= from_fill
            qty = from_cross + from_fill
            if qty:
                price = (from_cross * cross_price + from_fill * fill_price) / qty
                out.append(FillAllocation(item, qty, price))
    return out


def allocate_cross(decisions: Sequence[Decision], cross_price: float) -> list[FillAllocation]:
    """Book the exits and entries of a symbol that needs no order at all.

    The decisions must net to zero shares: they change hands between sleeves at
    ``cross_price`` (the official close) without a broker fill.
    """
    live = [item for item in decisions if _delta(item)]
    if len({item.symbol for item in live}) > 1 or sum(_delta(item) for item in live):
        raise ValueError("an internal cross needs the decisions of one symbol netting to zero")
    return [FillAllocation(item, item.qty, cross_price) for item in live]
