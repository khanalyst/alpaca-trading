"""The rule sleeves.

``build_sleeves`` is the only constructor the backtest, the simulator replay
and the live runner use, so all three run the same rules.
"""

from __future__ import annotations

from ..config import Config
from .base import BaseSleeve
from .ibs import IbsSleeve
from .rsi import RsiSleeve
from .xs_reversal import XsReversalSleeve

SLEEVE_CLASSES: dict[str, type[BaseSleeve]] = {
    "dip_buy": RsiSleeve,
    "rally_fade": RsiSleeve,
    "weak_close": IbsSleeve,
    "strong_close_fade": IbsSleeve,
    "xs_reversal": XsReversalSleeve,
}


def build_sleeves(config: Config) -> list[BaseSleeve]:
    """Return the enabled sleeves in configuration order.

    Raises ``book.config.ConfigError`` when a sleeve's parameters are missing,
    unknown or out of range, so a bad configuration stops the run before any
    decision is made.
    """
    return [SLEEVE_CLASSES[item.kind](item, config.universe.filters,
                                      require_easy_to_borrow=config.risk.require_easy_to_borrow)
            for item in config.enabled_sleeves()]
