"""The rule templates added for the research loop: trend, channel, streak,
turn of the month and cross-sectional momentum."""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from book.backtest import run_backtest
from book.config import ConfigError, UniverseFilters, from_mapping
from book.models import Group, Side
from book.sleeves.calendar import session_of_month, weekdays_left
from book.sleeves.streak import down_run
from tests.test_backtest import random_market
from tests.test_sleeves import day, frame, instrument, lot, make, run

RISE = [100.0 + i for i in range(80)]            # every close is a new high
FALL = [300.0 - i for i in range(80)]            # every close is a new low
TREND = {"lookback_days": 20, "trend_sma": 50}
CHANNEL = {"entry_days": 20, "exit_days": 10}
STREAK = {"down_days": 3, "trend_sma": 50, "exit_sma": 5, "max_hold_days": 4}
MONTH = {"enter_days_before_end": 2, "exit_trading_day": 2}
XS = {"lookback_days": 20, "skip_days": 5, "names_per_side": 1, "sector_neutral": 0}
XS_FILTERS = UniverseFilters(min_price=10.0, min_dollar_volume_20d=1_000_000.0,
                             min_history_bars=30)


# --------------------------------------------------------------------------
# Construction
# --------------------------------------------------------------------------

@pytest.mark.parametrize("kind, side, params, fragment", [
    ("trend_follow", Side.LONG, {"lookback_days": 20}, "trend_sma"),
    ("trend_follow", Side.SHORT, TREND, "needs side long"),
    ("breakout", Side.LONG, {"entry_days": 20, "exit_days": 20}, "exit_days must be below"),
    ("breakdown", Side.LONG, CHANNEL, "needs side short"),
    ("down_streak", Side.LONG, {**STREAK, "down_days": 1}, "at least 2"),
    ("turn_of_month", Side.LONG, {"enter_days_before_end": 0, "exit_trading_day": 2},
     "at least 1"),
    ("xs_momentum", Side.LONG, {**XS, "skip_days": 20}, "skip_days must be below"),
    ("xs_momentum", Side.LONG, {**XS, "extra": 1}, "unknown param"),
])
def test_bad_parameters_are_refused(kind, side, params, fragment):
    with pytest.raises(ConfigError, match=fragment):
        make(kind, params, side=side)


# --------------------------------------------------------------------------
# trend_follow
# --------------------------------------------------------------------------

def test_trend_follow_enters_in_an_uptrend_and_not_in_a_downtrend():
    sleeve = make("trend_follow", TREND)
    up = run(sleeve, {"SPY": frame(RISE)})
    assert [item.symbol for item in up.entries] == ["SPY"]
    assert up.entries[0].reason == "return20_positive_above_sma50"
    assert run(sleeve, {"SPY": frame(FALL)}).entries == ()
    # A short history has no moving average, so nothing fires.
    assert run(sleeve, {"SPY": frame(RISE[:40])}).entries == ()


def test_trend_follow_holds_above_the_average_and_exits_below_it():
    sleeve = make("trend_follow", TREND)
    held = frame(RISE)
    position = lot("SPY", Side.LONG, day(held, -10))
    assert run(sleeve, {"SPY": held}, lots=[position]).exits == ()
    broken = frame(RISE + [100.0])              # far below the 50-day average
    out = run(sleeve, {"SPY": broken}, lots=[position])
    assert [item.reason for item in out.exits] == ["close_below_trend_sma"]
    assert out.entries == ()                    # and no re-entry on the same close


# --------------------------------------------------------------------------
# breakout and breakdown
# --------------------------------------------------------------------------

def test_breakout_buys_a_new_closing_high_and_sells_a_new_closing_low():
    sleeve = make("breakout", CHANNEL)
    high = frame(RISE)
    assert [item.reason for item in run(sleeve, {"SPY": high}).entries] == [
        "new_20_session_high"]
    flat = frame(RISE + [RISE[-1] - 0.5])       # below the high, above the 10-day low
    position = lot("SPY", Side.LONG, day(flat, -5))
    out = run(sleeve, {"SPY": flat}, lots=[position])
    assert out.entries == () and out.exits == ()
    low = frame(RISE + [150.0])                 # the lowest close of the last ten
    assert [item.reason for item in run(sleeve, {"SPY": low}, lots=[position]).exits] == [
        "new_10_session_low"]


def test_breakdown_is_the_mirror_image_on_the_short_side():
    sleeve = make("breakdown", CHANNEL, side=Side.SHORT)
    out = run(sleeve, {"SPY": frame(FALL)})
    assert [(item.side, item.reason) for item in out.entries] == [
        (Side.SHORT, "new_20_session_low")]
    bounce = frame(FALL + [260.0])              # the highest close of the last ten
    position = lot("SPY", Side.SHORT, day(bounce, -5))
    assert [item.reason for item in run(sleeve, {"SPY": bounce}, lots=[position]).exits] == [
        "new_10_session_high"]


def test_channel_time_exit_only_when_asked_for():
    drift = frame(RISE + [RISE[-1] - 0.5] * 3)
    position = lot("SPY", Side.LONG, day(drift, -4))
    assert run(make("breakout", CHANNEL), {"SPY": drift}, lots=[position]).exits == ()
    timed = make("breakout", {**CHANNEL, "max_hold_days": 3})
    assert [item.reason for item in run(timed, {"SPY": drift}, lots=[position]).exits] == [
        "max_hold"]


# --------------------------------------------------------------------------
# down_streak
# --------------------------------------------------------------------------

def test_down_run_counts_consecutive_lower_closes():
    run_lengths = down_run(frame([10, 9, 8, 8, 7, 9, 8]))
    assert run_lengths.tolist() == [0, 1, 2, 0, 1, 0, 1]


def test_down_streak_buys_the_third_lower_close_above_the_trend():
    sleeve = make("down_streak", STREAK)
    two = frame(RISE + [178.0, 177.0])
    assert run(sleeve, {"SPY": two}).entries == ()
    three = frame(RISE + [178.0, 177.0, 176.0])
    out = run(sleeve, {"SPY": three})
    assert [item.reason for item in out.entries] == ["3_lower_closes"]
    below_trend = frame(FALL)                   # lower closes, but under the average
    assert run(sleeve, {"SPY": below_trend}).entries == ()


def test_down_streak_exits_on_recovery_or_after_the_maximum_hold():
    sleeve = make("down_streak", STREAK)
    recovered = frame(RISE + [178.0, 177.0, 176.0, 185.0])
    position = lot("SPY", Side.LONG, day(recovered, -2))
    assert [item.reason for item in run(sleeve, {"SPY": recovered}, lots=[position]).exits] == [
        "close_above_exit_sma"]
    stuck = frame(RISE + [178.0, 177.0, 176.0] + [170.0] * 4)
    old = lot("SPY", Side.LONG, day(stuck, -5))
    assert [item.reason for item in run(sleeve, {"SPY": stuck}, lots=[old]).exits] == [
        "max_hold"]


# --------------------------------------------------------------------------
# turn_of_month
# --------------------------------------------------------------------------

def test_calendar_helpers_count_weekdays_left_and_sessions_of_the_month():
    df = frame(np.full(45, 50.0), start="2023-01-02")     # 2 January to 3 March 2023
    left = dict(zip(df.index.date, weekdays_left(df)))
    assert left[date(2023, 1, 31)] == 1 and left[date(2023, 1, 30)] == 2
    assert left[date(2023, 1, 2)] == 22
    number = dict(zip(df.index.date, session_of_month(df)))
    assert number[date(2023, 1, 2)] == 1 and number[date(2023, 2, 1)] == 1
    assert number[date(2023, 2, 2)] == 2 and number[date(2023, 3, 3)] == 3


def test_turn_of_month_enters_in_the_last_weekdays_and_exits_early_next_month():
    sleeve = make("turn_of_month", MONTH)
    history = pd.bdate_range(end="2023-01-31", periods=80)

    def upto(last: str) -> pd.DataFrame:
        index = pd.bdate_range(history[0], last)
        return frame(np.full(len(index), 50.0), start=str(history[0].date()))

    assert run(sleeve, {"SPY": upto("2023-01-27")}).entries == ()       # three weekdays left
    out = run(sleeve, {"SPY": upto("2023-01-30")})                       # two left
    assert [item.reason for item in out.entries] == ["last_2_weekdays_of_month"]
    position = lot("SPY", Side.LONG, date(2023, 1, 30))
    assert run(sleeve, {"SPY": upto("2023-01-31")}, lots=[position]).exits == ()
    assert run(sleeve, {"SPY": upto("2023-02-01")}, lots=[position]).exits == ()
    done = run(sleeve, {"SPY": upto("2023-02-02")}, lots=[position])
    assert [item.reason for item in done.exits] == ["turn_of_month_done"]
    assert done.entries == ()


# --------------------------------------------------------------------------
# xs_momentum and the long-only switch
# --------------------------------------------------------------------------

def momentum_bars(last: str = "2023-03-01") -> dict:
    """Three stocks: A rose, B is flat, C fell.  The last bar opens March."""
    index = pd.bdate_range(end=last, periods=60)
    n = len(index)
    paths = {"A": np.linspace(50, 100, n), "B": np.full(n, 60.0), "C": np.linspace(100, 50, n)}
    return {symbol: frame(path, volumes=np.full(n, 5e6), start=str(index[0].date()))
            for symbol, path in paths.items()}


def stock_instruments(bars: dict) -> dict:
    return {symbol: instrument(symbol, Group.STOCK, "Tech") for symbol in bars}


def test_xs_momentum_buys_the_strongest_and_shorts_the_weakest_on_a_new_month():
    sleeve = make("xs_momentum", XS, groups=(Group.STOCK,), filters=XS_FILTERS)
    bars = momentum_bars()
    out = run(sleeve, bars, stock_instruments(bars))
    assert {(item.symbol, item.side, item.reason) for item in out.entries} == {
        ("A", Side.LONG, "xs_strongest"), ("C", Side.SHORT, "xs_weakest")}
    mid_month = momentum_bars("2023-03-15")
    assert run(sleeve, mid_month, stock_instruments(mid_month)).entries == ()


def test_xs_momentum_long_only_leaves_the_short_side_out_and_rotates_monthly():
    sleeve = make("xs_momentum", {**XS, "long_only": 1}, groups=(Group.STOCK,),
                  filters=XS_FILTERS)
    bars = momentum_bars()
    instruments = stock_instruments(bars)
    assert [(item.symbol, item.side) for item in run(sleeve, bars, instruments).entries] == [
        ("A", Side.LONG)]
    # Last month's pick that is not selected again is closed; a reselected one is kept.
    stale = lot("B", Side.LONG, date(2023, 2, 1))
    kept = lot("A", Side.LONG, date(2023, 2, 1))
    out = run(sleeve, bars, instruments, lots=[stale, kept])
    assert [(item.symbol, item.reason) for item in out.exits] == [("B", "monthly_rebalance")]
    assert out.entries == ()


def test_xs_reversal_long_only_keeps_the_weakest_names_only():
    sleeve = make("xs_reversal", {"lookback_days": 5, "names_per_side": 1, "sector_neutral": 0,
                                  "long_only": 1}, groups=(Group.STOCK,), filters=XS_FILTERS)
    bars = momentum_bars("2023-03-06")          # a Monday
    out = run(sleeve, bars, stock_instruments(bars))
    assert [(item.symbol, item.side, item.reason) for item in out.entries] == [
        ("C", Side.LONG, "xs_loser")]


# --------------------------------------------------------------------------
# The new rules in the backtest: no look-ahead
# --------------------------------------------------------------------------

def research_rule_config():
    etf, stock = ["index_etf", "sector_etf"], ["stock"]
    sleeves = [
        {"name": "trend", "kind": "trend_follow", "side": "long", "groups": etf,
         "priority": 10, "size_multiplier": 0.5, "params": {"lookback_days": 20, "trend_sma": 50}},
        {"name": "high", "kind": "breakout", "side": "long", "groups": stock, "priority": 20,
         "size_multiplier": 0.5, "params": {"entry_days": 20, "exit_days": 10}},
        {"name": "low", "kind": "breakdown", "side": "short", "groups": stock, "priority": 30,
         "size_multiplier": 0.5, "params": {"entry_days": 20, "exit_days": 10}},
        {"name": "streak", "kind": "down_streak", "side": "long", "groups": etf + stock,
         "priority": 40, "size_multiplier": 0.5,
         "params": {"down_days": 3, "trend_sma": 50, "exit_sma": 5, "max_hold_days": 5}},
        {"name": "month", "kind": "turn_of_month", "side": "long", "groups": ["index_etf"],
         "priority": 50, "size_multiplier": 0.5,
         "params": {"enter_days_before_end": 2, "exit_trading_day": 2}},
        {"name": "mom", "kind": "xs_momentum", "side": "long", "groups": stock, "priority": 60,
         "size_multiplier": 0.5,
         "params": {"lookback_days": 40, "skip_days": 5, "names_per_side": 2,
                    "sector_neutral": 1}},
    ]
    stocks = {f"S{i}": ("Tech" if i % 2 else "Energy") for i in range(1, 9)}
    return from_mapping({
        "universe": {"index_etfs": ["SPY", "QQQ"], "sector_etfs": {"XLF": "Financials"},
                     "stocks_file": None, "stocks": stocks,
                     "filters": {"min_price": 5.0, "min_dollar_volume_20d": 1_000_000.0,
                                 "min_history_bars": 60}},
        "sleeves": sleeves})


def test_the_new_rules_do_not_look_ahead():
    bars = random_market(21)
    cfg = research_rule_config()
    index = bars["SPY"].index
    start, cut, end = index[100].date(), index[330].date(), index[-1].date()
    full = run_backtest(cfg, bars, start=start, end=end)

    truncated = {symbol: df.loc[:pd.Timestamp(cut)] for symbol, df in bars.items()}
    early = run_backtest(cfg, truncated, start=start, end=cut)
    other = random_market(99)
    rewritten = {symbol: pd.concat([df.loc[:pd.Timestamp(cut)],
                                    other[symbol].loc[pd.Timestamp(cut):].iloc[1:] * 3.0])
                 for symbol, df in bars.items()}
    altered = run_backtest(cfg, rewritten, start=start, end=end)

    expected = [(when, decision) for when, decision in full.decisions if when <= cut]
    assert early.decisions == expected
    assert [(when, decision) for when, decision in altered.decisions if when <= cut] == expected
    pd.testing.assert_series_equal(early.equity, full.equity.loc[:pd.Timestamp(cut)])

    # The comparison is meaningful: every new rule traded, on both sides.
    assert set(full.trades["sleeve"]) == {"trend", "high", "low", "streak", "month", "mom"}
    assert set(full.trades["side"]) == {"long", "short"}
    assert len(expected) > 200 and len(full.decisions) > len(expected)
    assert altered.decisions != full.decisions
