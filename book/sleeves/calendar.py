"""The ``turn_of_month`` sleeve: hold across the change of month.

It buys at the close once ``enter_days_before_end`` or fewer weekdays of the
month remain, the session included, and sells at the close of the
``exit_trading_day``-th session of the next month.

No calendar of future sessions is used.  The entry counts weekdays, so a
market holiday at the end of a month moves the entry one session; the exit
counts the bars the month has actually had.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import SleeveConfig, UniverseFilters
from ..models import Lot, Side
from .base import SymbolRuleSleeve, View, cached, close


def weekdays_left(df: pd.DataFrame) -> np.ndarray:
    """Weekdays remaining in each row's month, that row's day included."""
    days = df.index.values.astype("datetime64[D]")
    next_month = (days.astype("datetime64[M]") + np.timedelta64(1, "M")).astype(
        "datetime64[D]")
    return np.busday_count(days, next_month).astype(float)


def session_of_month(df: pd.DataFrame) -> np.ndarray:
    """1 for the first bar of each calendar month, 2 for the second, and so on."""
    months = pd.Series(df.index.year * 12 + df.index.month, index=df.index)
    return (months.groupby(months).cumcount() + 1).to_numpy(dtype=float)


class TurnOfMonthSleeve(SymbolRuleSleeve):
    SIDES = {"turn_of_month": Side.LONG}
    REQUIRED = {"turn_of_month": ("enter_days_before_end", "exit_trading_day")}

    def __init__(self, config: SleeveConfig, filters: UniverseFilters, *,
                 require_easy_to_borrow: bool) -> None:
        super().__init__(config, filters, require_easy_to_borrow=require_easy_to_borrow)
        self.side = Side.LONG
        self.enter_days = self._whole("enter_days_before_end")
        self.exit_day = self._whole("exit_trading_day")
        self.entry_reason = f"last_{self.enter_days}_weekdays_of_month"

    def _setup(self, view: View) -> tuple[float, str, dict[str, float]] | None:
        left = view.value(cached(view.df, "weekdays_left", weekdays_left))
        if left > self.enter_days:
            return None
        return 1.0, self.entry_reason, {"close": view.value(close(view.df)),
                                        "weekdays_left": left}

    def _exit(self, view: View, lot: Lot) -> tuple[str, dict[str, float]] | None:
        session = view.df.index[view.pos]
        entered = lot.entry_date
        if (session.year, session.month) == (entered.year, entered.month):
            return None
        number = view.value(cached(view.df, "session_of_month", session_of_month))
        if number < self.exit_day:
            return None
        return "turn_of_month_done", {"close": view.value(close(view.df)),
                                      "session_of_month": number,
                                      "holding_days": float(self._holding_days(view, lot))}
