"""Universe construction and entry eligibility."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from book.config import UniverseConfig, UniverseFilters
from book.models import Group, Instrument, Side
from book.universe import build_instruments, entry_eligibility

UNIVERSE = UniverseConfig(index_etfs=("SPY",), sector_etfs={"XLF": "Financials"},
                          stocks_file=None, stocks={"AAPL": "Information Technology"})
FILTERS = UniverseFilters(min_price=10.0, min_dollar_volume_20d=1_000_000.0,
                          min_history_bars=30)


def _bars(n: int = 40, close: float = 50.0, volume: float = 100_000.0) -> pd.DataFrame:
    index = pd.bdate_range("2024-01-02", periods=n)
    return pd.DataFrame({"open": close, "high": close, "low": close, "close": close,
                         "volume": volume}, index=index, dtype=float)


def _instrument(group: Group = Group.STOCK, **flags) -> Instrument:
    values = {"tradable": True, "shortable": True, "easy_to_borrow": True, **flags}
    return Instrument("AAPL", group, "Information Technology", **values)


def test_build_instruments_without_flags_makes_everything_tradable_and_shortable():
    out = build_instruments(UNIVERSE)
    assert list(out) == ["SPY", "XLF", "AAPL"]
    assert out["SPY"] == Instrument("SPY", Group.INDEX_ETF, "", True, True, True)
    assert out["XLF"] == Instrument("XLF", Group.SECTOR_ETF, "Financials", True, True, True)
    assert out["AAPL"].group is Group.STOCK and out["AAPL"].sector == "Information Technology"


def test_build_instruments_merges_broker_flags_and_keeps_config_group_and_sector():
    flags = {"SPY": Instrument("SPY", Group.STOCK, "placeholder", True, True, False),
             "XLF": Instrument("XLF", Group.STOCK, "", False, False, False)}
    out = build_instruments(UNIVERSE, flags)
    assert out["SPY"] == Instrument("SPY", Group.INDEX_ETF, "", True, True, False)
    assert out["XLF"] == Instrument("XLF", Group.SECTOR_ETF, "Financials", False, False, False)
    # The broker did not report AAPL: nothing may be opened in it.
    assert out["AAPL"] == Instrument("AAPL", Group.STOCK, "Information Technology",
                                     False, False, False)


@pytest.mark.parametrize("instrument, bars, side, require_etb, expected", [
    (_instrument(), _bars(), Side.LONG, True, None),
    (_instrument(), _bars(), Side.SHORT, True, None),
    (_instrument(tradable=False), _bars(), Side.LONG, True, "not_tradable"),
    (_instrument(), _bars(n=29), Side.LONG, True, "short_history"),
    (_instrument(), _bars(n=30), Side.LONG, True, None),
    (_instrument(), _bars(close=9.99, volume=1e9), Side.LONG, True, "below_min_price"),
    (_instrument(), _bars(close=10.0, volume=1e9), Side.LONG, True, None),
    (_instrument(), _bars(close=50.0, volume=19_999.0), Side.LONG, True,
     "below_min_dollar_volume"),
    (_instrument(), _bars(close=50.0, volume=20_000.0), Side.LONG, True, None),
    # The dollar-volume floor applies to stocks only.
    (_instrument(Group.INDEX_ETF), _bars(volume=1.0), Side.LONG, True, None),
    (_instrument(Group.SECTOR_ETF), _bars(volume=1.0), Side.LONG, True, None),
    (_instrument(shortable=False), _bars(), Side.SHORT, True, "not_shortable"),
    (_instrument(shortable=False), _bars(), Side.LONG, True, None),
    (_instrument(easy_to_borrow=False), _bars(), Side.SHORT, True, "not_easy_to_borrow"),
    (_instrument(easy_to_borrow=False), _bars(), Side.SHORT, False, None),
    (_instrument(easy_to_borrow=False), _bars(), Side.LONG, True, None),
    # Order of the checks: the first failing one is reported.
    (_instrument(tradable=False, shortable=False), _bars(n=5, close=1.0), Side.SHORT, True,
     "not_tradable"),
    (_instrument(shortable=False), _bars(n=5, close=1.0), Side.SHORT, True, "short_history"),
])
def test_entry_eligibility_reason_codes(instrument, bars, side, require_etb, expected):
    assert entry_eligibility(instrument, bars, side, FILTERS,
                             require_easy_to_borrow=require_etb) == expected


def test_dollar_volume_uses_the_last_twenty_sessions_only():
    bars = _bars(n=40, close=50.0, volume=1.0)
    bars.iloc[-20:, bars.columns.get_loc("volume")] = 20_000.0
    assert entry_eligibility(_instrument(), bars, Side.LONG, FILTERS,
                             require_easy_to_borrow=True) is None
    bars.iloc[-1, bars.columns.get_loc("volume")] = 19_000.0
    assert entry_eligibility(_instrument(), bars, Side.LONG, FILTERS,
                             require_easy_to_borrow=True) == "below_min_dollar_volume"


def test_stock_with_fewer_than_twenty_bars_fails_the_dollar_volume_check():
    filters = UniverseFilters(min_price=1.0, min_dollar_volume_20d=1.0, min_history_bars=5)
    assert entry_eligibility(_instrument(), _bars(n=19, volume=1e9), Side.LONG, filters,
                             require_easy_to_borrow=True) == "below_min_dollar_volume"


def test_nan_close_is_refused():
    bars = _bars()
    bars.iloc[-1, bars.columns.get_loc("close")] = np.nan
    assert entry_eligibility(_instrument(), bars, Side.LONG, FILTERS,
                             require_easy_to_borrow=True) == "below_min_price"


def _research_bars(close: float, raw_close: float, split_factor: float,
                   volume: float) -> pd.DataFrame:
    """Public research bars: adjusted prices plus the traded price columns."""
    bars = _bars(close=close, volume=volume)
    bars["raw_close"] = raw_close
    bars["split_factor"] = split_factor
    return bars


def test_price_floor_reads_the_traded_price_when_the_frame_has_it():
    # Adjusted 5, traded 50 (a 10 for 1 split came later): eligible.
    bars = _research_bars(close=5.0, raw_close=50.0, split_factor=10.0, volume=1e6)
    assert entry_eligibility(_instrument(), bars, Side.LONG, FILTERS,
                             require_easy_to_borrow=True) is None
    # The same adjusted price without the column is refused, as before.
    plain = bars[["open", "high", "low", "close", "volume"]]
    assert entry_eligibility(_instrument(), plain, Side.LONG, FILTERS,
                             require_easy_to_borrow=True) == "below_min_price"
    # A reverse split later can put the traded price under the floor.
    reverse = _research_bars(close=40.0, raw_close=5.0, split_factor=0.125, volume=1e6)
    assert entry_eligibility(_instrument(), reverse, Side.LONG, FILTERS,
                             require_easy_to_borrow=True) == "below_min_price"


def test_dollar_volume_undoes_only_the_dividend_scaling():
    # Source close 40 (split-adjusted), traded 80 after a 2 for 1 split, and
    # dividends that bring the adjusted close to 20.  Volume 30,000 is
    # split-adjusted, so the traded value is 40 * 30,000 = 1.2 million.
    bars = _research_bars(close=20.0, raw_close=80.0, split_factor=2.0, volume=30_000.0)
    assert entry_eligibility(_instrument(), bars, Side.LONG, FILTERS,
                             require_easy_to_borrow=True) is None
    # On adjusted prices the value is 600,000, under the floor of a million.
    plain = bars[["open", "high", "low", "close", "volume"]]
    assert entry_eligibility(_instrument(), plain, Side.LONG, FILTERS,
                             require_easy_to_borrow=True) == "below_min_dollar_volume"
    thin = _research_bars(close=20.0, raw_close=80.0, split_factor=2.0, volume=24_000.0)
    assert entry_eligibility(_instrument(), thin, Side.LONG, FILTERS,
                             require_easy_to_borrow=True) == "below_min_dollar_volume"
