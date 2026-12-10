"""RSI pullback sleeves: ``dip_buy`` (long) and ``rally_fade`` (short).

``dip_buy`` buys a sharp short-term drop inside a long-term uptrend and sells
once the close recovers above a short moving average.  ``rally_fade`` is its
mirror image: it shorts a sharp rise inside a downtrend.  Both give up after
``max_hold_days`` sessions.
"""

from __future__ import annotations

from .. import indicators
from ..config import SleeveConfig, UniverseFilters
from ..models import Lot, Side
from .base import SymbolRuleSleeve, View, cached, close, sma

MAX_HOLD = "max_hold"


class RsiSleeve(SymbolRuleSleeve):
    SIDES = {"dip_buy": Side.LONG, "rally_fade": Side.SHORT}
    REQUIRED = {
        "dip_buy": ("rsi_period", "rsi_below", "trend_sma", "exit_sma", "max_hold_days"),
        "rally_fade": ("rsi_period", "rsi_above", "trend_sma", "exit_sma", "max_hold_days"),
    }

    def __init__(self, config: SleeveConfig, filters: UniverseFilters, *,
                 require_easy_to_borrow: bool) -> None:
        super().__init__(config, filters, require_easy_to_borrow=require_easy_to_borrow)
        self.side = self.SIDES[config.kind]
        self.rsi_period = self._whole("rsi_period")
        self.threshold = self._between(
            "rsi_below" if self.side is Side.LONG else "rsi_above", 0.0, 100.0)
        self.trend_sma = self._whole("trend_sma")
        self.exit_sma = self._whole("exit_sma")
        self.max_hold_days = self._whole("max_hold_days")
        word = "below" if self.side is Side.LONG else "above"
        self.entry_reason = f"rsi{self.rsi_period}_{word}_{self.threshold:g}"
        self.exit_reason = f"close_{'above' if self.side is Side.LONG else 'below'}_exit_sma"

    def _setup(self, view: View) -> tuple[float, str, dict[str, float]] | None:
        period = self.rsi_period
        rsi = view.value(cached(view.df, ("rsi", period),
                                lambda d: indicators.rsi(d["close"], period)))
        price = view.value(close(view.df))
        trend = view.value(sma(view.df, self.trend_sma))
        # The sign turns "below the threshold, above the trend" into its
        # mirror image for the short side.  NaN compares false, so a short
        # history can never fire.
        sign = self.side.sign
        strength = sign * (self.threshold - rsi)
        if not (strength > 0 and sign * (price - trend) > 0):
            return None
        return strength, self.entry_reason, {"close": price, "rsi": rsi, "trend_sma": trend}

    def _exit(self, view: View, lot: Lot) -> tuple[str, dict[str, float]] | None:
        held = self._holding_days(view, lot)
        if held < 1:        # never close a lot on the session it was opened
            return None
        price = view.value(close(view.df))
        level = view.value(sma(view.df, self.exit_sma))
        signal = {"close": price, "exit_sma": level, "holding_days": float(held)}
        if lot.side.sign * (price - level) > 0:
            return self.exit_reason, signal
        if held >= self.max_hold_days:
            return MAX_HOLD, signal
        return None
