"""Daily-bar indicators used by the sleeves and the universe filters.

Every function is vectorised, returns a Series aligned to the input index and
is causal: the value on a row depends on that row and earlier rows only.  The
backtest relies on that property to compute each indicator once per symbol and
read it back day by day without looking ahead.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

# Event-gap filter constants (contract section 4).
EVENT_GAP_BASELINE_SESSIONS = 20
EVENT_GAP_RETURN_MULTIPLE = 3.0
EVENT_GAP_VOLUME_MULTIPLE = 2.5


def sma(series: pd.Series, n: int) -> pd.Series:
    """Simple moving average over ``n`` rows including the current one.

    NaN until ``n`` rows exist, so a rule comparing against it cannot fire on
    a short history.
    """
    return series.rolling(n, min_periods=n).mean()


def rsi(close: pd.Series, period: int) -> pd.Series:
    """Wilder's RSI on closes.

    The first value sits on row ``period`` and uses the simple average of the
    first ``period`` gains and losses; later values use Wilder's smoothing
    ``avg = (previous_avg * (period - 1) + current) / period``.  A window with
    no movement at all has no defined RSI and reads 50 (neutral), so it can
    trigger neither a dip nor a rally rule.
    """
    out = pd.Series(np.nan, index=close.index, dtype=float)
    if len(close) <= period:
        return out
    change = close.diff()
    averages = []
    for moves in (change.clip(lower=0.0), (-change).clip(lower=0.0)):
        seeded = moves.iloc[period:].copy()
        seeded.iloc[0] = moves.iloc[1:period + 1].mean()
        # With adjust=False the recursion is y[t] = (1 - a) * y[t-1] + a * x[t],
        # which is Wilder's smoothing for a = 1 / period, started at the seed.
        averages.append(seeded.ewm(alpha=1.0 / period, adjust=False).mean())
    gain, loss = averages
    total = gain + loss
    out.iloc[period:] = np.where(total > 0, 100.0 * gain / total.where(total > 0, 1.0), 50.0)
    return out


def ibs(df: pd.DataFrame) -> pd.Series:
    """Internal bar strength: where the close sits in the day's range.

    ``(close - low) / (high - low)``, defined as 0.5 when the range is zero.
    """
    span = df["high"] - df["low"]
    value = (df["close"] - df["low"]) / span.where(span > 0)
    return value.where(span > 0, 0.5)


def avg_dollar_volume(df: pd.DataFrame, n: int = 20) -> pd.Series:
    """Mean daily traded value over the last ``n`` rows (NaN until ``n`` exist).

    A day's value is ``close * volume``.  Public research bars carry
    ``raw_close`` and ``split_factor`` (see ``book.public_data``); for them the
    day's value is ``raw_close / split_factor * volume``, which undoes the
    dividend scaling of ``close`` so that the figure is what actually traded.
    """
    if "raw_close" in df.columns:
        value = df["raw_close"] / df["split_factor"] * df["volume"]
    else:
        value = df["close"] * df["volume"]
    return value.rolling(n, min_periods=n).mean()


def event_gap(df: pd.DataFrame) -> pd.Series:
    """True where the event-gap filter blocks an entry on that row.

    A session is a shock when its absolute close-to-close return exceeds three
    times the mean absolute return of the 20 sessions before it and its volume
    exceeds 2.5 times the mean volume of those same sessions.  The filter is
    on for a shock session and for the session after it, because a news-driven
    move rarely mean-reverts the way an ordinary dip does.
    """
    n = EVENT_GAP_BASELINE_SESSIONS
    move = df["close"].pct_change().abs()
    base_move = move.shift(1).rolling(n, min_periods=n).mean()
    base_volume = df["volume"].shift(1).rolling(n, min_periods=n).mean()
    shock = ((move > EVENT_GAP_RETURN_MULTIPLE * base_move)
             & (df["volume"] > EVENT_GAP_VOLUME_MULTIPLE * base_volume))
    return shock | shock.shift(1, fill_value=False)


def lookback_return(close: pd.Series, n: int) -> pd.Series:
    """Simple return over the last ``n`` rows: ``close / close[n rows ago] - 1``."""
    return close / close.shift(n) - 1.0
