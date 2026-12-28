"""The ``down_streak`` sleeve: buy a run of lower closes inside an uptrend.

It enters after ``down_days`` consecutive lower closes while the close is
above the ``trend_sma`` average, and sells once the close recovers above the
``exit_sma`` average or after ``max_hold_days`` sessions.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import SleeveConfig, UniverseFilters
from ..models import Lot, Side
from .base import SymbolRuleSleeve, View, cached, close, sma

MAX_HOLD = "max_hold"


def down_run(df: pd.DataFrame) -> np.ndarray:
    """For every row, the number of consecutive lower closes ending on it."""
    lower = (df["close"].diff() < 0).to_numpy()
    out = np.zeros(len(lower), dtype=float)
    for position in range(1, len(lower)):
        out[position] = out[position - 1] + 1.0 if lower[position] else 0.0
    return out


class DownStreakSleeve(SymbolRuleSleeve):
    SIDES = {"down_streak": Side.LONG}
    REQUIRED = {"down_streak": ("down_days", "trend_sma", "exit_sma", "max_hold_days")}

    def __init__(self, config: SleeveConfig, filters: UniverseFilters, *,
                 require_easy_to_borrow: bool) -> None:
        super().__init__(config, filters, require_easy_to_borrow=require_easy_to_borrow)
        self.side = Side.LONG
        self.down_days = self._whole("down_days", minimum=2)
        self.trend_sma = self._whole("trend_sma", minimum=2)
        self.exit_sma = self._whole("exit_sma", minimum=2)
        self.max_hold_days = self._whole("max_hold_days")
        self.entry_reason = f"{self.down_days}_lower_closes"

    def _setup(self, view: View) -> tuple[float, str, dict[str, float]] | None:
        run = view.value(cached(view.df, "down_run", down_run))
        price = view.value(close(view.df))
        trend = view.value(sma(view.df, self.trend_sma))
        if not (run >= self.down_days and price > trend):      # NaN compares false
            return None
        return run, self.entry_reason, {"close": price, "down_run": run, "trend_sma": trend}

    def _exit(self, view: View, lot: Lot) -> tuple[str, dict[str, float]] | None:
        held = self._holding_days(view, lot)
        if held < 1:        # never close a lot on the session it was opened
            return None
        price = view.value(close(view.df))
        level = view.value(sma(view.df, self.exit_sma))
        signal = {"close": price, "exit_sma": level, "holding_days": float(held)}
        if price > level:
            return "close_above_exit_sma", signal
        if held >= self.max_hold_days:
            return MAX_HOLD, signal
        return None
