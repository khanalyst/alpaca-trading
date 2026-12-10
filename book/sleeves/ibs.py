"""Closing-range sleeves: ``weak_close`` (long) and ``strong_close_fade`` (short).

``weak_close`` buys a close near the day's low; ``strong_close_fade`` shorts a
close near the day's high inside a downtrend.  Both use a rolling time exit:
the lot is closed ``max_hold_days`` sessions after the most recent signal day,
so a repeat signal extends the lot instead of exiting and re-entering.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from .. import indicators
from ..config import ConfigError, SleeveConfig, UniverseFilters
from ..models import Lot, Side
from .base import SymbolRuleSleeve, View, cached, close, sma

TIME_EXIT = "time_exit"


class IbsSleeve(SymbolRuleSleeve):
    SIDES = {"weak_close": Side.LONG, "strong_close_fade": Side.SHORT}
    REQUIRED = {
        "weak_close": ("ibs_below", "max_hold_days"),
        "strong_close_fade": ("ibs_above", "trend_sma", "max_hold_days"),
    }
    # weak_close has no trend filter unless trend_sma is given and positive.
    OPTIONAL = {"weak_close": ("trend_sma",)}

    def __init__(self, config: SleeveConfig, filters: UniverseFilters, *,
                 require_easy_to_borrow: bool) -> None:
        super().__init__(config, filters, require_easy_to_borrow=require_easy_to_borrow)
        self.side = self.SIDES[config.kind]
        self.threshold = self._between(
            "ibs_below" if self.side is Side.LONG else "ibs_above", 0.0, 1.0)
        self.max_hold_days = self._whole("max_hold_days")
        self.trend_sma = (self._whole("trend_sma", minimum=0)
                          if "trend_sma" in config.params else 0)
        if self.side is Side.SHORT and self.trend_sma < 1:
            raise ConfigError(f"sleeve {self.name}: trend_sma must be a whole number "
                              "of at least 1")
        word = "below" if self.side is Side.LONG else "above"
        self.entry_reason = f"ibs_{word}_{self.threshold:g}"

    def _last_signal(self, df: pd.DataFrame) -> np.ndarray:
        """For every row, the position of the latest row on or before it where
        the entry condition held (-1 when it never has)."""
        def compute(d: pd.DataFrame) -> np.ndarray:
            sign = self.side.sign
            held = sign * (self.threshold - cached(d, "ibs", indicators.ibs)) > 0
            if self.trend_sma:
                held &= sign * (close(d) - sma(d, self.trend_sma)) > 0
            return np.maximum.accumulate(np.where(held, np.arange(len(d)), -1))
        return cached(df, ("ibs_signal", self.side, self.threshold, self.trend_sma), compute)

    def _setup(self, view: View) -> tuple[float, str, dict[str, float]] | None:
        if self._last_signal(view.df)[view.pos] != view.pos:
            return None
        ibs = view.value(cached(view.df, "ibs", indicators.ibs))
        signal = {"close": view.value(close(view.df)), "ibs": ibs}
        if self.trend_sma:
            signal["trend_sma"] = view.value(sma(view.df, self.trend_sma))
        return self.side.sign * (self.threshold - ibs), self.entry_reason, signal

    def _exit(self, view: View, lot: Lot) -> tuple[str, dict[str, float]] | None:
        anchor = max(self._entry_pos(view, lot), int(self._last_signal(view.df)[view.pos]))
        since = view.pos - anchor
        if since < self.max_hold_days:
            return None
        return TIME_EXIT, {"close": view.value(close(view.df)),
                           "sessions_since_signal": float(since),
                           "holding_days": float(self._holding_days(view, lot))}
