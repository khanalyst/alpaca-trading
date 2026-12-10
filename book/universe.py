"""Universe construction and the common entry-eligibility checks.

``build_instruments`` turns the configured universe into ``Instrument``
records, merging in the broker's tradable/shortable/easy-to-borrow flags when
they are available.  ``entry_eligibility`` is the single gate every sleeve
applies before it proposes an entry; it never affects exits.

The price floor and the dollar-volume floor are about what the share actually
traded at.  Live frames come from the broker and need nothing special.  Public
research frames carry ``raw_close`` and ``split_factor`` (``book.public_data``):
the price floor then reads ``raw_close``, and the dollar volume is
``raw_close / split_factor * volume`` (computed in
``book.indicators.avg_dollar_volume``), so neither later splits nor dividends
move a stock across a floor in the backtest.
"""

from __future__ import annotations

from typing import Mapping

import pandas as pd

from .config import UniverseConfig, UniverseFilters
from .indicators import avg_dollar_volume
from .models import Group, Instrument, Side

DOLLAR_VOLUME_SESSIONS = 20

# Reason codes, in the order the checks run.
NOT_TRADABLE = "not_tradable"
SHORT_HISTORY = "short_history"
BELOW_MIN_PRICE = "below_min_price"
BELOW_MIN_DOLLAR_VOLUME = "below_min_dollar_volume"
NOT_SHORTABLE = "not_shortable"
NOT_EASY_TO_BORROW = "not_easy_to_borrow"


def build_instruments(universe: UniverseConfig,
                      flags: Mapping[str, Instrument] | None = None) -> dict[str, Instrument]:
    """Return symbol -> ``Instrument`` for the whole configured universe.

    Group and sector always come from the configuration.  With ``flags`` (the
    broker's ``asset_flags`` result) the three trading flags are copied from
    the broker, and a symbol the broker did not report is marked untradable so
    that nothing can be opened in it.  With ``flags`` None every instrument is
    tradable, shortable and easy to borrow: the backtest default, where no
    broker exists to ask.
    """
    out: dict[str, Instrument] = {}
    for symbol, (group, sector) in universe.groups().items():
        if flags is None:
            out[symbol] = Instrument(symbol, group, sector, tradable=True,
                                     shortable=True, easy_to_borrow=True)
            continue
        flag = flags.get(symbol)
        if flag is None:
            out[symbol] = Instrument(symbol, group, sector, tradable=False)
        else:
            out[symbol] = Instrument(symbol, group, sector, tradable=flag.tradable,
                                     shortable=flag.shortable,
                                     easy_to_borrow=flag.easy_to_borrow)
    return out


def entry_eligibility(instrument: Instrument, bars_df: pd.DataFrame, side: Side,
                      filters: UniverseFilters, *,
                      require_easy_to_borrow: bool) -> str | None:
    """Return the reason code that blocks an entry, or None when eligible.

    ``bars_df`` holds the symbol's bars up to and including the session being
    decided; its last row is that session.  The checks run in a fixed order so
    the same setup always reports the same reason.
    """
    if not instrument.tradable:
        return NOT_TRADABLE
    if len(bars_df) < filters.min_history_bars:
        return SHORT_HISTORY
    # Public research bars carry the price actually traded; adjusted closes
    # would put a stock that split later far below the floor.  Broker frames
    # have no such column, and their last row is the unadjusted session bar.
    price = "raw_close" if "raw_close" in bars_df.columns else "close"
    if not bars_df[price].iloc[-1] >= filters.min_price:
        return BELOW_MIN_PRICE
    if instrument.group is Group.STOCK:
        recent = bars_df.iloc[-DOLLAR_VOLUME_SESSIONS:]
        liquidity = avg_dollar_volume(recent, DOLLAR_VOLUME_SESSIONS).iloc[-1]
        # A NaN average (fewer than 20 bars) fails the comparison and is refused.
        if not liquidity >= filters.min_dollar_volume_20d:
            return BELOW_MIN_DOLLAR_VOLUME
    if side is Side.SHORT:
        if not instrument.shortable:
            return NOT_SHORTABLE
        if require_easy_to_borrow and not instrument.easy_to_borrow:
            return NOT_EASY_TO_BORROW
    return None
