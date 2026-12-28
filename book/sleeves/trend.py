"""Trend sleeves: ``trend_follow``, ``breakout`` (long) and ``breakdown`` (short).

``trend_follow`` holds an instrument while its return over ``lookback_days``
sessions is positive and its close is above a long moving average, and sells
when the close falls below that average.  ``breakout`` buys a new
``entry_days``-session closing high and sells at a new ``exit_days``-session
closing low; ``breakdown`` is its mirror image on the short side.  A positive
``max_hold_days`` adds a time exit to the two channel rules.
"""

from __future__ import annotations

from .. import indicators
from ..config import ConfigError, SleeveConfig, UniverseFilters
from ..models import Lot, Side
from .base import SymbolRuleSleeve, View, cached, close, sma

MAX_HOLD = "max_hold"


class TrendFollowSleeve(SymbolRuleSleeve):
    SIDES = {"trend_follow": Side.LONG}
    REQUIRED = {"trend_follow": ("lookback_days", "trend_sma")}

    def __init__(self, config: SleeveConfig, filters: UniverseFilters, *,
                 require_easy_to_borrow: bool) -> None:
        super().__init__(config, filters, require_easy_to_borrow=require_easy_to_borrow)
        self.side = Side.LONG
        self.lookback_days = self._whole("lookback_days")
        self.trend_sma = self._whole("trend_sma", minimum=2)
        self.entry_reason = f"return{self.lookback_days}_positive_above_sma{self.trend_sma}"

    def _setup(self, view: View) -> tuple[float, str, dict[str, float]] | None:
        n = self.lookback_days
        momentum = view.value(cached(view.df, ("lookback_return", n),
                                     lambda d: indicators.lookback_return(d["close"], n)))
        price = view.value(close(view.df))
        trend = view.value(sma(view.df, self.trend_sma))
        # NaN compares false, so a short history can never fire.
        if not (momentum > 0 and price > trend):
            return None
        return momentum, self.entry_reason, {"close": price, "lookback_return": momentum,
                                             "trend_sma": trend}

    def _exit(self, view: View, lot: Lot) -> tuple[str, dict[str, float]] | None:
        held = self._holding_days(view, lot)
        if held < 1:        # never close a lot on the session it was opened
            return None
        price = view.value(close(view.df))
        trend = view.value(sma(view.df, self.trend_sma))
        if price < trend:
            return "close_below_trend_sma", {"close": price, "trend_sma": trend,
                                             "holding_days": float(held)}
        return None


class ChannelSleeve(SymbolRuleSleeve):
    SIDES = {"breakout": Side.LONG, "breakdown": Side.SHORT}
    REQUIRED = {"breakout": ("entry_days", "exit_days"),
                "breakdown": ("entry_days", "exit_days")}
    # No time exit unless max_hold_days is given and positive.
    OPTIONAL = {"breakout": ("max_hold_days",), "breakdown": ("max_hold_days",)}

    def __init__(self, config: SleeveConfig, filters: UniverseFilters, *,
                 require_easy_to_borrow: bool) -> None:
        super().__init__(config, filters, require_easy_to_borrow=require_easy_to_borrow)
        self.side = self.SIDES[config.kind]
        self.entry_days = self._whole("entry_days", minimum=2)
        self.exit_days = self._whole("exit_days", minimum=2)
        if self.exit_days >= self.entry_days:
            raise ConfigError(f"sleeve {self.name}: exit_days must be below entry_days")
        self.max_hold_days = (self._whole("max_hold_days", minimum=0)
                              if "max_hold_days" in config.params else 0)
        word = "high" if self.side is Side.LONG else "low"
        self.entry_reason = f"new_{self.entry_days}_session_{word}"
        self.exit_reason = (f"new_{self.exit_days}_session_"
                            f"{'low' if self.side is Side.LONG else 'high'}")

    def _extreme(self, view: View, days: int, highest: bool) -> float:
        """The highest or lowest close of the last ``days`` rows, the session
        included (NaN until that many rows exist)."""
        def compute(d, days=days, highest=highest):
            window = d["close"].rolling(days, min_periods=days)
            return window.max() if highest else window.min()
        return view.value(cached(view.df, ("close_extreme", days, highest), compute))

    def _setup(self, view: View) -> tuple[float, str, dict[str, float]] | None:
        long = self.side is Side.LONG
        price = view.value(close(view.df))
        level = self._extreme(view, self.entry_days, highest=long)
        if not (price >= level if long else price <= level):     # NaN compares false
            return None
        # A fresh extreme against the exit channel: how far the move has run.
        other = self._extreme(view, self.exit_days, highest=not long)
        strength = abs(price / other - 1.0) if other > 0 else 0.0
        return strength, self.entry_reason, {"close": price, "entry_level": level}

    def _exit(self, view: View, lot: Lot) -> tuple[str, dict[str, float]] | None:
        held = self._holding_days(view, lot)
        if held < 1:        # never close a lot on the session it was opened
            return None
        long = lot.side is Side.LONG
        price = view.value(close(view.df))
        level = self._extreme(view, self.exit_days, highest=not long)
        signal = {"close": price, "exit_level": level, "holding_days": float(held)}
        if (price <= level) if long else (price >= level):
            return self.exit_reason, signal
        if self.max_hold_days and held >= self.max_hold_days:
            return MAX_HOLD, signal
        return None
