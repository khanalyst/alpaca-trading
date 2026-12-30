"""Shared machinery for the rule sleeves.

A sleeve is a pure function of its ``SleeveContext``.  The base class supplies
what every rule needs: parameter validation, the row of the session being
decided, the holding-day count, the common entry gate (eligibility and the
event-gap filter) and a per-frame indicator cache.

Look-ahead protection: a sleeve reads the row dated ``ctx.session_date`` and
earlier rows only.  Rows after that date are never read, so the backtest may
hand over one long frame per symbol and reuse it every day (which is what
makes the indicator cache effective), while the live runner hands over a frame
that ends at the session.  Both go through exactly the same code.  A symbol
without a bar for the session date is left alone for that session: no entry,
no exit, no skip.

Frames must not be edited in place once a sleeve has seen them, with one
exception the cache checks for: the last row (the provisional session bar)
may be rewritten, and the indicators are then recomputed.
"""

from __future__ import annotations

import math
import weakref
from typing import Any, Callable, Hashable, Mapping, Sequence

import numpy as np
import pandas as pd

from .. import indicators
from ..config import ConfigError, SleeveConfig, UniverseFilters
from ..models import (EntryIntent, ExitIntent, Instrument, Lot, Side, SleeveContext,
                      SleeveOutput, SleeveSkip)
from ..universe import entry_eligibility

EVENT_GAP_FILTER = "event_gap_filter"


class _Entry:
    """Cached arrays of one frame, with what is needed to notice a change."""

    __slots__ = ("ref", "length", "last_row", "store")

    def __init__(self, df: pd.DataFrame, ref: weakref.ref) -> None:
        self.ref = ref
        self.length = len(df)
        self.last_row = _last_row(df)
        self.store: dict[Hashable, np.ndarray] = {}


_CACHE: dict[int, _Entry] = {}       # id(frame) -> entry; an entry dies with its frame


def _last_row(df: pd.DataFrame) -> tuple:
    """The last row's values, compared by value whatever the column types."""
    return tuple(df.iloc[-1].tolist()) if len(df) else ()


def _entry(df: pd.DataFrame) -> _Entry:
    ident = id(df)
    entry = _CACHE.get(ident)
    if entry is None or entry.ref() is not df or entry.length != len(df):
        def forget(ref: weakref.ref, ident: int = ident) -> None:
            if ident in _CACHE and _CACHE[ident].ref is ref:
                del _CACHE[ident]
        entry = _CACHE[ident] = _Entry(df, weakref.ref(df, forget))
    return entry


def cached(df: pd.DataFrame, key: Hashable,
           compute: Callable[[pd.DataFrame], pd.Series | np.ndarray]) -> np.ndarray:
    """Return ``compute(df)`` as an array, computed once per frame and key."""
    store = _entry(df).store
    if key not in store:
        store[key] = np.asarray(compute(df))
    return store[key]


def _revalidate(df: pd.DataFrame) -> None:
    """Forget cached arrays if the frame's last row was rewritten in place.

    The last row is the one a caller may legitimately refresh (the session's
    provisional bar), and a stale indicator there would mean a wrong order.
    """
    entry = _entry(df)
    last_row = _last_row(df)
    if entry.last_row != last_row:
        entry.store.clear()
        entry.last_row = last_row


def close(df: pd.DataFrame) -> np.ndarray:
    return cached(df, "close", lambda d: d["close"].to_numpy(dtype=float))


def sma(df: pd.DataFrame, n: int) -> np.ndarray:
    return cached(df, ("sma", n), lambda d: indicators.sma(d["close"], n))


def iso_week(day: Any) -> tuple[int, int]:
    """(ISO year, ISO week) of a date or timestamp; tuples order chronologically."""
    year, week, _ = day.isocalendar()
    return year, week


class View:
    """One symbol's frame and the position of the session row in it."""

    __slots__ = ("df", "pos")

    def __init__(self, df: pd.DataFrame, pos: int) -> None:
        self.df = df
        self.pos = pos

    def value(self, array: np.ndarray) -> float:
        return float(array[self.pos])


class BaseSleeve:
    """Common behaviour of every rule.  Subclasses implement ``evaluate``."""

    SIDES: Mapping[str, Side] = {}                       # kind -> required config side
    REQUIRED: Mapping[str, tuple[str, ...]] = {}         # kind -> required params
    OPTIONAL: Mapping[str, tuple[str, ...]] = {}         # kind -> optional params
    # Universe symbols this sleeve leaves alone (``build_sleeves`` sets it to the
    # extra ETFs for every sleeve without ``include_extra_etfs``).
    excluded: frozenset[str] = frozenset()

    def __init__(self, config: SleeveConfig, filters: UniverseFilters, *,
                 require_easy_to_borrow: bool) -> None:
        self.config = config
        self.name = config.name
        self.filters = filters
        self.require_easy_to_borrow = require_easy_to_borrow
        required = self.REQUIRED[config.kind]
        missing = [key for key in required if key not in config.params]
        if missing:
            raise ConfigError(f"sleeve {config.name} ({config.kind}): "
                              f"missing param(s) {', '.join(missing)}")
        allowed = set(required) | set(self.OPTIONAL.get(config.kind, ()))
        unknown = sorted(set(config.params) - allowed)
        if unknown:
            raise ConfigError(f"sleeve {config.name} ({config.kind}): "
                              f"unknown param(s) {', '.join(unknown)}")
        if config.side is not self.SIDES[config.kind]:
            raise ConfigError(f"sleeve {config.name}: kind {config.kind} needs "
                              f"side {self.SIDES[config.kind].value}")

    # ---- parameter helpers -------------------------------------------------

    def _finite(self, key: str) -> float:
        """A parameter as a finite number; anything else is a ConfigError."""
        try:
            value = float(self.config.params[key])
        except (TypeError, ValueError):
            value = math.nan
        if not math.isfinite(value):
            raise ConfigError(f"sleeve {self.name}: {key} must be a finite number")
        return value

    def _whole(self, key: str, *, minimum: int = 1) -> int:
        """A parameter that must be a whole number of at least ``minimum``."""
        value = self._finite(key)
        if value != int(value) or value < minimum:
            raise ConfigError(f"sleeve {self.name}: {key} must be a whole number "
                              f"of at least {minimum}")
        return int(value)

    def _between(self, key: str, low: float, high: float) -> float:
        """A threshold that must lie strictly between ``low`` and ``high``."""
        value = self._finite(key)
        if not low < value < high:
            raise ConfigError(f"sleeve {self.name}: {key} must be between {low:g} and {high:g}")
        return value

    # ---- shared rule machinery ---------------------------------------------

    def symbols(self, instruments: Mapping[str, Instrument]) -> list[str]:
        """The universe symbols this sleeve trades, in alphabetical order."""
        return sorted(symbol for symbol, item in instruments.items()
                      if item.group in self.config.groups and symbol not in self.excluded)

    def _own_lots(self, ctx: SleeveContext) -> dict[str, list[Lot]]:
        """This sleeve's open lots by symbol, in a stable order."""
        out: dict[str, list[Lot]] = {}
        for lot in sorted(ctx.open_lots, key=lambda item: item.lot_id):
            if lot.sleeve == self.name and lot.is_open:
                out.setdefault(lot.symbol, []).append(lot)
        return out

    @staticmethod
    def _view(ctx: SleeveContext, symbol: str, session: pd.Timestamp) -> View | None:
        """The session row of ``symbol``, or None when it has no bar that day."""
        df = ctx.bars.get(symbol)
        if df is None or len(df) == 0:
            return None
        pos = int(df.index.searchsorted(session, side="right")) - 1
        if pos < 0 or df.index[pos] != session:
            return None
        if pos == len(df) - 1:
            _revalidate(df)
        return View(df, pos)

    @staticmethod
    def _entry_pos(view: View, lot: Lot) -> int:
        """Position of the last bar on or before the lot's entry date."""
        return int(view.df.index.searchsorted(pd.Timestamp(lot.entry_date), side="right")) - 1

    def _holding_days(self, view: View, lot: Lot) -> int:
        """Bars strictly after the entry date, up to and including the session."""
        return view.pos - self._entry_pos(view, lot)

    def _admit(self, ctx: SleeveContext, symbol: str, side: Side, view: View, *,
               strength: float, reason: str,
               signal: Mapping[str, float]) -> EntryIntent | SleeveSkip:
        """Turn a setup into an entry, or into a skip when a gate refuses it."""
        blocked = entry_eligibility(ctx.instruments[symbol], view.df.iloc[:view.pos + 1], side,
                                    self.filters,
                                    require_easy_to_borrow=self.require_easy_to_borrow)
        if blocked is None and self.config.event_gap_filter:
            if cached(view.df, "event_gap", indicators.event_gap)[view.pos]:
                blocked = EVENT_GAP_FILTER
        if blocked is not None:
            return SleeveSkip(self.name, symbol, side, blocked, dict(signal))
        return EntryIntent(self.name, symbol, side, float(strength), reason, dict(signal))


class SymbolRuleSleeve(BaseSleeve):
    """A rule decided one symbol at a time (the RSI and IBS sleeves).

    Subclasses set ``side`` and implement ``_setup`` (the entry condition on
    the session row) and ``_exit`` (the exit condition for one open lot).
    """

    side: Side

    def _setup(self, view: View) -> tuple[float, str, dict[str, float]] | None:
        """Return (strength, reason, signal) when the entry condition holds."""
        raise NotImplementedError

    def _exit(self, view: View, lot: Lot) -> tuple[str, dict[str, float]] | None:
        """Return (reason, signal) when the lot should be closed today."""
        raise NotImplementedError

    def evaluate(self, ctx: SleeveContext) -> SleeveOutput:
        session = pd.Timestamp(ctx.session_date)
        lots = self._own_lots(ctx)
        universe = set(self.symbols(ctx.instruments))
        exits: list[ExitIntent] = []
        outcomes: list[EntryIntent | SleeveSkip] = []
        # Lots in symbols that have left the universe are still managed to exit.
        for symbol in sorted(universe | set(lots)):
            view = self._view(ctx, symbol, session)
            if view is None:
                continue
            for lot in lots.get(symbol, ()):
                found = self._exit(view, lot)
                if found is not None:
                    exits.append(ExitIntent(self.name, lot.lot_id, symbol, found[0], found[1]))
            if symbol in lots or symbol not in universe:
                continue
            setup = self._setup(view)
            if setup is not None:
                outcomes.append(self._admit(ctx, symbol, self.side, view, strength=setup[0],
                                            reason=setup[1], signal=setup[2]))
        entries, skips = split(outcomes)
        return SleeveOutput(entries, tuple(exits), skips)


def split(outcomes: Sequence[EntryIntent | SleeveSkip]) -> tuple[tuple[EntryIntent, ...],
                                                                 tuple[SleeveSkip, ...]]:
    """Separate admitted entries from skips, keeping their order."""
    entries = tuple(item for item in outcomes if isinstance(item, EntryIntent))
    skips = tuple(item for item in outcomes if isinstance(item, SleeveSkip))
    return entries, skips
