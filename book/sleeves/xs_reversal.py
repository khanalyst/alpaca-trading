"""Cross-sectional sleeves: ``xs_reversal`` (weekly) and ``xs_momentum`` (monthly).

``xs_reversal``: on the first session of each ISO week the sleeve ranks the
eligible stocks by their return over ``lookback_days`` sessions, buys the
weakest and shorts the strongest, and closes last week's lots that were not
selected again.

``xs_momentum``: on the first session of each calendar month the sleeve ranks
its instruments by their return from ``lookback_days`` sessions ago to
``skip_days`` sessions ago, buys the strongest and shorts the weakest, and
closes last month's lots that were not selected again.

With ``sector_neutral`` = 1 the ranking is done inside each sector and names
are taken round-robin across sectors, so no sector dominates either side.
With ``long_only`` = 1 the short side is left out.
"""

from __future__ import annotations

import math
from typing import Any

import pandas as pd

from .. import indicators
from ..config import ConfigError, SleeveConfig, UniverseFilters
from ..models import (EntryIntent, ExitIntent, Side, SleeveContext, SleeveOutput, SleeveSkip)
from ..universe import entry_eligibility
from .base import BaseSleeve, View, cached, close, iso_week, split

WEEKLY_REBALANCE = "weekly_rebalance"
MONTHLY_REBALANCE = "monthly_rebalance"
ENTRY_REASON = {Side.LONG: "xs_loser", Side.SHORT: "xs_winner"}
MOMENTUM_ENTRY_REASON = {Side.LONG: "xs_strongest", Side.SHORT: "xs_weakest"}

Ranked = tuple[str, float, float]   # symbol, lookback return, z-score within its pool


class XsReversalSleeve(BaseSleeve):
    SIDES = {"xs_reversal": Side.LONG}
    REQUIRED = {"xs_reversal": ("lookback_days", "names_per_side", "sector_neutral")}
    OPTIONAL = {"xs_reversal": ("long_only",)}
    LONG_STRONGEST = False              # reversal buys the weakest names
    REBALANCE = WEEKLY_REBALANCE
    REASONS = ENTRY_REASON

    def __init__(self, config: SleeveConfig, filters: UniverseFilters, *,
                 require_easy_to_borrow: bool) -> None:
        super().__init__(config, filters, require_easy_to_borrow=require_easy_to_borrow)
        self.lookback_days = self._whole("lookback_days")
        self.names_per_side = self._whole("names_per_side")
        self.sector_neutral = bool(self._whole("sector_neutral", minimum=0))
        self.long_only = ("long_only" in config.params
                          and bool(self._whole("long_only", minimum=0)))

    @staticmethod
    def _period(day: Any) -> tuple[int, int]:
        """The rebalance period a date belongs to; tuples order chronologically."""
        return iso_week(day)

    def _score(self, view: View) -> float:
        """The value the names are ranked by on the session row."""
        n = self.lookback_days
        return view.value(cached(view.df, ("lookback_return", n),
                                 lambda d: indicators.lookback_return(d["close"], n)))

    def evaluate(self, ctx: SleeveContext) -> SleeveOutput:
        session = pd.Timestamp(ctx.session_date)
        lots = self._own_lots(ctx)
        universe = self.symbols(ctx.instruments)
        views = {symbol: view for symbol in sorted(set(universe) | set(lots))
                 if (view := self._view(ctx, symbol, session)) is not None}
        if not self._period_starts(views, session):
            return SleeveOutput()
        picks = self._select(ctx, [symbol for symbol in universe if symbol in views], views)
        week = self._period(session)
        exits: list[ExitIntent] = []
        for symbol, held in lots.items():
            if symbol not in views:
                continue
            for lot in held:
                again = symbol in picks and picks[symbol][0] is lot.side
                if self._period(lot.entry_date) < week and not again:
                    view = views[symbol]
                    exits.append(ExitIntent(self.name, lot.lot_id, symbol, self.REBALANCE,
                                            {"close": view.value(close(view.df))}))
        outcomes: list[EntryIntent | SleeveSkip] = []
        for symbol, (side, value, zscore) in picks.items():
            if symbol in lots:      # held over, or still closing: no new entry
                continue
            view = views[symbol]
            outcomes.append(self._admit(
                ctx, symbol, side, view, strength=abs(zscore), reason=self.REASONS[side],
                signal={"close": view.value(close(view.df)), "lookback_return": value,
                        "zscore": zscore}))
        entries, skips = split(outcomes)
        return SleeveOutput(entries, tuple(sorted(exits, key=lambda item: item.lot_id)), skips)

    def _period_starts(self, views: dict[str, View], session: pd.Timestamp) -> bool:
        """True when the session opens a new rebalance period (an ISO week
        for the reversal, a calendar month for momentum).

        The previous session is the latest earlier bar across the sleeve's
        symbols, so one stock returning from a halt mid-week cannot trigger a
        rebalance of its own.
        """
        earlier = [view.df.index[view.pos - 1] for view in views.values() if view.pos > 0]
        return bool(earlier) and self._period(max(earlier)) != self._period(session)

    def _select(self, ctx: SleeveContext, symbols: list[str],
                views: dict[str, View]) -> dict[str, tuple[Side, float, float]]:
        """Return symbol -> (side, lookback return, z-score) for this week's names."""
        pools: dict[str, list[tuple[float, str]]] = {}
        for symbol in symbols:
            view = views[symbol]
            value = self._score(view)
            # The ranking pool is side-neutral, so it uses the long-side gate;
            # borrow checks apply later, to the names picked for the short side.
            if not math.isfinite(value) or entry_eligibility(
                    ctx.instruments[symbol], view.df.iloc[:view.pos + 1], Side.LONG,
                    self.filters, require_easy_to_borrow=self.require_easy_to_borrow):
                continue
            sector = ctx.instruments[symbol].sector if self.sector_neutral else ""
            pools.setdefault(sector, []).append((value, symbol))
        weakest: list[list[Ranked]] = []
        strongest: list[list[Ranked]] = []
        for members in pools.values():
            ranked = _with_zscores(sorted(members))
            half = len(ranked) // 2          # a name is never on both sides
            weakest.append(ranked[:half])
            strongest.append(ranked[::-1][:half])
        picks: dict[str, tuple[Side, float, float]] = {}
        bought, shorted = (strongest, weakest) if self.LONG_STRONGEST else (weakest, strongest)
        sides = ((Side.LONG, bought),) if self.long_only else (
            (Side.LONG, bought), (Side.SHORT, shorted))
        for side, queues in sides:
            for symbol, value, zscore in _round_robin(queues, self.names_per_side):
                picks[symbol] = (side, value, zscore)
        return picks


class XsMomentumSleeve(XsReversalSleeve):
    SIDES = {"xs_momentum": Side.LONG}
    REQUIRED = {"xs_momentum": ("lookback_days", "skip_days", "names_per_side",
                                "sector_neutral")}
    OPTIONAL = {"xs_momentum": ("long_only",)}
    LONG_STRONGEST = True
    REBALANCE = MONTHLY_REBALANCE
    REASONS = MOMENTUM_ENTRY_REASON

    def __init__(self, config: SleeveConfig, filters: UniverseFilters, *,
                 require_easy_to_borrow: bool) -> None:
        super().__init__(config, filters, require_easy_to_borrow=require_easy_to_borrow)
        self.skip_days = self._whole("skip_days", minimum=0)
        if self.skip_days >= self.lookback_days:
            raise ConfigError(f"sleeve {self.name}: skip_days must be below lookback_days")

    @staticmethod
    def _period(day: Any) -> tuple[int, int]:
        return day.year, day.month

    def _score(self, view: View) -> float:
        """Return from ``lookback_days`` sessions ago to ``skip_days`` sessions ago."""
        far, near = self.lookback_days, self.skip_days
        return view.value(cached(
            view.df, ("skipped_return", far, near),
            lambda d: d["close"].shift(near) / d["close"].shift(far) - 1.0))


def _with_zscores(ranked: list[tuple[float, str]]) -> list[Ranked]:
    """Attach each name's z-score within its pool (0 when the pool has no spread)."""
    values = [value for value, _ in ranked]
    mean = sum(values) / len(values)
    spread = math.sqrt(sum((value - mean) ** 2 for value in values) / len(values))
    return [(symbol, value, (value - mean) / spread if spread > 0 else 0.0)
            for value, symbol in ranked]


def _round_robin(queues: list[list[Ranked]], count: int) -> list[Ranked]:
    """Take the best-ranked name of every pool, then the second, and so on.

    Within a round the most extreme z-score goes first (ties by symbol), which
    decides who is left out when ``count`` is reached mid-round.
    """
    out: list[Ranked] = []
    for depth in range(max((len(queue) for queue in queues), default=0)):
        layer = [queue[depth] for queue in queues if len(queue) > depth]
        out.extend(sorted(layer, key=lambda item: (-abs(item[2]), item[0])))
        if len(out) >= count:
            break
    return out[:count]
