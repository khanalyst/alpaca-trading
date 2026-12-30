"""The rule sleeves.

``build_sleeves`` is the only constructor the backtest, the simulator replay
and the live runner use, so all three run the same rules.
"""

from __future__ import annotations

from ..config import Config
from .base import BaseSleeve
from .calendar import TurnOfMonthSleeve
from .ibs import IbsSleeve
from .rsi import RsiSleeve
from .streak import DownStreakSleeve
from .trend import ChannelSleeve, TrendFollowSleeve
from .xs_reversal import XsMomentumSleeve, XsReversalSleeve

SLEEVE_CLASSES: dict[str, type[BaseSleeve]] = {
    "dip_buy": RsiSleeve,
    "rally_fade": RsiSleeve,
    "weak_close": IbsSleeve,
    "xs_reversal": XsReversalSleeve,
    "trend_follow": TrendFollowSleeve,
    "breakout": ChannelSleeve,
    "breakdown": ChannelSleeve,
    "down_streak": DownStreakSleeve,
    "turn_of_month": TurnOfMonthSleeve,
    "xs_momentum": XsMomentumSleeve,
}


def build_sleeves(config: Config) -> list[BaseSleeve]:
    """Return the enabled sleeves in configuration order.

    Raises ``book.config.ConfigError`` when a sleeve's parameters are missing,
    unknown or out of range, so a bad configuration stops the run before any
    decision is made.
    """
    extras = frozenset(config.universe.extra_etfs)
    sleeves = []
    for item in config.enabled_sleeves():
        sleeve = SLEEVE_CLASSES[item.kind](
            item, config.universe.filters,
            require_easy_to_borrow=config.risk.require_easy_to_borrow)
        if not item.include_extra_etfs:
            sleeve.excluded = extras
        sleeves.append(sleeve)
    return sleeves
