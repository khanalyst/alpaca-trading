"""Table-driven tests for the rule sleeves: every entry, exit and skip reason."""

from __future__ import annotations

import random
from datetime import date

import numpy as np
import pandas as pd
import pytest

from book.config import (Config, ConfigError, RiskConfig, SleeveConfig, UniverseConfig,
                         UniverseFilters)
from book.interfaces import Sleeve
from book.models import (Group, Instrument, Lot, Side, SleeveContext, SleeveOutput,
                         SleeveStatus)
from book.sleeves import build_sleeves

FILTERS = UniverseFilters(min_price=10.0, min_dollar_volume_20d=1_000_000.0,
                          min_history_bars=55)
START = "2023-01-02"            # a Monday

DIP = {"rsi_period": 2, "rsi_below": 10, "trend_sma": 50, "exit_sma": 5, "max_hold_days": 3}
FADE = {"rsi_period": 2, "rsi_above": 90, "trend_sma": 50, "exit_sma": 5, "max_hold_days": 3}

# Sixty sessions rising by 2 a day (100 to 218): the Wilder averages settle at
# gain 2, loss 0.  A drop of 38 then gives gain 1, loss 19: RSI(2) = 5 exactly,
# and the close of 180 is still above the 50-day average of about 168.
RISE = [100.0 + 2 * i for i in range(60)]
DROP = RISE + [180.0]
# The mirror image for the short side: 300 falling to 182, then a jump to 220
# (RSI 95) that stays below the 50-day average of about 230.
FALL = [300.0 - 2 * i for i in range(60)]
JUMP = FALL + [220.0]


def frame(closes, *, highs=None, lows=None, volumes=None, start: str = START) -> pd.DataFrame:
    closes = np.asarray(closes, dtype=float)
    n = len(closes)
    return pd.DataFrame({
        "open": closes,
        "high": closes + 1.0 if highs is None else np.asarray(highs, dtype=float),
        "low": closes - 1.0 if lows is None else np.asarray(lows, dtype=float),
        "close": closes,
        "volume": np.full(n, 1_000_000.0) if volumes is None else np.asarray(volumes, float),
    }, index=pd.bdate_range(start, periods=n))


def instrument(symbol: str = "SPY", group: Group = Group.INDEX_ETF, sector: str = "",
               **flags) -> Instrument:
    values = {"tradable": True, "shortable": True, "easy_to_borrow": True, **flags}
    return Instrument(symbol, group, sector, **values)


def make(kind: str, params: dict, *, side: Side = Side.LONG,
         groups: tuple[Group, ...] = (Group.INDEX_ETF,), event_gap_filter: bool = False,
         filters: UniverseFilters = FILTERS, require_etb: bool = True):
    cfg = SleeveConfig(name="rule", kind=kind, side=side, groups=groups, params=params,
                       event_gap_filter=event_gap_filter)
    config = Config(universe=UniverseConfig(stocks_file=None, filters=filters), sleeves=(cfg,),
                    risk=RiskConfig(require_easy_to_borrow=require_etb))
    (sleeve,) = build_sleeves(config)
    return sleeve


def lot(symbol: str, side: Side, entry: date, *, sleeve: str = "rule",
        lot_id: str | None = None) -> Lot:
    return Lot(lot_id or f"{entry}/{sleeve}/{symbol}/{side.value}", sleeve, symbol, side, 10,
               entry, 100.0)


def run(sleeve, bars: dict, instruments: dict | None = None, lots=(),
        session: date | None = None) -> SleeveOutput:
    instruments = instruments or {symbol: instrument(symbol) for symbol in bars}
    session = session or max(df.index[-1] for df in bars.values()).date()
    return sleeve.evaluate(SleeveContext(session, bars, instruments, tuple(lots)))


def day(df: pd.DataFrame, offset: int = -1) -> date:
    return df.index[offset].date()


# --------------------------------------------------------------------------
# Construction
# --------------------------------------------------------------------------

def test_build_sleeves_returns_enabled_sleeves_in_config_order():
    sleeves = (
        SleeveConfig("b", "weak_close", Side.LONG, (Group.INDEX_ETF,),
                     params={"ibs_below": 0.2, "max_hold_days": 1}),
        SleeveConfig("off", "dip_buy", Side.LONG, (Group.INDEX_ETF,),
                     status=SleeveStatus.DISABLED, params={}),
        SleeveConfig("a", "dip_buy", Side.LONG, (Group.SECTOR_ETF,), params=DIP),
    )
    built = build_sleeves(Config(universe=UniverseConfig(stocks_file=None), sleeves=sleeves))
    assert [item.name for item in built] == ["b", "a"]
    assert all(isinstance(item, Sleeve) for item in built)
    instruments = {"XLF": instrument("XLF", Group.SECTOR_ETF), "SPY": instrument("SPY"),
                   "XLE": instrument("XLE", Group.SECTOR_ETF)}
    assert built[0].symbols(instruments) == ["SPY"]
    assert built[1].symbols(instruments) == ["XLE", "XLF"]


@pytest.mark.parametrize("kind, side, params, fragment", [
    ("dip_buy", Side.LONG, {k: v for k, v in DIP.items() if k != "exit_sma"}, "exit_sma"),
    ("dip_buy", Side.LONG, {k: v for k, v in DIP.items() if k != "rsi_below"}, "rsi_below"),
    ("rally_fade", Side.SHORT, DIP, "rsi_above"),
    ("weak_close", Side.LONG, {"ibs_below": 0.2}, "max_hold_days"),
    ("strong_close_fade", Side.SHORT, {"ibs_above": 0.8, "max_hold_days": 1}, "trend_sma"),
    ("xs_reversal", Side.LONG, {"lookback_days": 5, "names_per_side": 2}, "sector_neutral"),
    ("dip_buy", Side.LONG, {**DIP, "typo": 1}, "unknown param(s) typo"),
    ("dip_buy", Side.LONG, {**DIP, "rsi_period": 2.5}, "rsi_period"),
    ("dip_buy", Side.LONG, {**DIP, "max_hold_days": 0}, "max_hold_days"),
    ("dip_buy", Side.LONG, {**DIP, "rsi_below": 100}, "rsi_below"),
    ("dip_buy", Side.LONG, {**DIP, "trend_sma": float("nan")}, "trend_sma must be a finite"),
    ("dip_buy", Side.LONG, {**DIP, "max_hold_days": float("inf")}, "max_hold_days must be a fin"),
    ("dip_buy", Side.LONG, {**DIP, "rsi_below": float("nan")}, "rsi_below must be a finite"),
    ("weak_close", Side.LONG, {"ibs_below": 1.2, "max_hold_days": 1}, "ibs_below"),
    ("strong_close_fade", Side.SHORT,
     {"ibs_above": 0.8, "max_hold_days": 1, "trend_sma": 0}, "trend_sma"),
    ("dip_buy", Side.SHORT, DIP, "side long"),
    ("rally_fade", Side.LONG, FADE, "side short"),
    ("xs_reversal", Side.SHORT,
     {"lookback_days": 5, "names_per_side": 2, "sector_neutral": 1}, "side long"),
])
def test_invalid_parameters_are_rejected_at_construction(kind, side, params, fragment):
    with pytest.raises(ConfigError) as error:
        make(kind, params, side=side)
    assert "rule" in str(error.value) and fragment in str(error.value)


# --------------------------------------------------------------------------
# dip_buy and rally_fade
# --------------------------------------------------------------------------

def test_dip_buy_entry_with_hand_computed_strength():
    out = run(make("dip_buy", DIP), {"SPY": frame(DROP)})
    (entry,) = out.entries
    assert (entry.sleeve, entry.symbol, entry.side) == ("rule", "SPY", Side.LONG)
    assert entry.reason == "rsi2_below_10"
    assert entry.strength == pytest.approx(5.0)
    assert entry.signal["rsi"] == pytest.approx(5.0)
    assert entry.signal["close"] == 180.0
    assert entry.signal["trend_sma"] == pytest.approx((sum(RISE[11:]) + 180.0) / 50)
    assert out.exits == () and out.skips == ()


def test_rally_fade_entry_with_hand_computed_strength():
    out = run(make("rally_fade", FADE, side=Side.SHORT), {"SPY": frame(JUMP)})
    (entry,) = out.entries
    assert entry.side is Side.SHORT and entry.reason == "rsi2_above_90"
    assert entry.strength == pytest.approx(5.0)
    assert entry.signal["rsi"] == pytest.approx(95.0)


@pytest.mark.parametrize("kind, params, side, closes", [
    ("dip_buy", DIP, Side.LONG, RISE + [217.0]),       # RSI 66.7: not oversold
    ("dip_buy", DIP, Side.LONG, RISE + [150.0]),       # oversold but below the trend average
    ("dip_buy", DIP, Side.LONG, JUMP),                 # the short setup does not trigger a long
    ("rally_fade", FADE, Side.SHORT, FALL + [183.0]),  # RSI 33.3: not overbought
    ("rally_fade", FADE, Side.SHORT, FALL + [250.0]),  # overbought but above the trend average
    ("rally_fade", FADE, Side.SHORT, DROP),
    ("dip_buy", DIP, Side.LONG, DROP[-30:]),           # too short for the 50-day average
])
def test_rsi_sleeves_stay_silent_without_a_setup(kind, params, side, closes):
    assert run(make(kind, params, side=side), {"SPY": frame(closes)}) == SleeveOutput()


SPIKE = [1_000_000.0] * 60 + [3_000_000.0]     # 3 times the usual volume on the drop

SKIP_CASES = [
    # kind, params, side, closes, instrument, make() overrides, volumes, expected reason
    ("dip_buy", DIP, Side.LONG, DROP, instrument(tradable=False), {}, None, "not_tradable"),
    ("dip_buy", DIP, Side.LONG, DROP, instrument(),
     {"filters": UniverseFilters(min_history_bars=62)}, None, "short_history"),
    ("dip_buy", DIP, Side.LONG, DROP, instrument(),
     {"filters": UniverseFilters(min_price=180.01, min_history_bars=55)}, None,
     "below_min_price"),
    ("dip_buy", DIP, Side.LONG, DROP, instrument(group=Group.STOCK, sector="Tech"),
     {"groups": (Group.STOCK,),
      "filters": UniverseFilters(min_dollar_volume_20d=1e12, min_history_bars=55)}, None,
     "below_min_dollar_volume"),
    ("dip_buy", DIP, Side.LONG, DROP, instrument(), {"event_gap_filter": True}, SPIKE,
     "event_gap_filter"),
    ("rally_fade", FADE, Side.SHORT, JUMP, instrument(shortable=False), {}, None,
     "not_shortable"),
    ("rally_fade", FADE, Side.SHORT, JUMP, instrument(easy_to_borrow=False), {}, None,
     "not_easy_to_borrow"),
    ("rally_fade", FADE, Side.SHORT, JUMP, instrument(), {"event_gap_filter": True}, SPIKE,
     "event_gap_filter"),
]


@pytest.mark.parametrize("kind, params, side, closes, inst, overrides, volumes, reason",
                         SKIP_CASES)
def test_rsi_setups_that_fail_a_gate_become_skips(kind, params, side, closes, inst, overrides,
                                                  volumes, reason):
    sleeve = make(kind, params, side=side, **overrides)
    out = run(sleeve, {"SPY": frame(closes, volumes=volumes)}, {"SPY": inst})
    (skip,) = out.skips
    assert (skip.sleeve, skip.symbol, skip.side, skip.reason) == ("rule", "SPY", side, reason)
    assert "rsi" in skip.signal
    assert out.entries == () and out.exits == ()


@pytest.mark.parametrize("overrides, inst, volumes", [
    ({"event_gap_filter": True}, instrument(), None),          # big move, ordinary volume
    ({"event_gap_filter": False}, instrument(), SPIKE),        # filter switched off
    ({"require_etb": False}, instrument(easy_to_borrow=False), None),
])
def test_gates_that_do_not_apply_let_the_entry_through(overrides, inst, volumes):
    side = Side.SHORT if "require_etb" in overrides else Side.LONG
    kind, params, closes = (("rally_fade", FADE, JUMP) if side is Side.SHORT
                            else ("dip_buy", DIP, DROP))
    out = run(make(kind, params, side=side, **overrides),
              {"SPY": frame(closes, volumes=volumes)}, {"SPY": inst})
    assert len(out.entries) == 1 and out.skips == ()


def test_event_gap_filter_also_blocks_the_session_after_the_shock():
    # Shock session: a drop to 200 on 3 times the usual volume (RSI 10, no
    # setup yet).  The next session falls to 190 on ordinary volume: RSI 5 and
    # still above the trend, so the setup fires one session after the shock.
    closes = RISE + [200.0, 190.0]
    volumes = [1_000_000.0] * 60 + [3_000_000.0, 1_000_000.0]
    bars = {"SPY": frame(closes, volumes=volumes)}
    out = run(make("dip_buy", DIP, event_gap_filter=True), bars)
    assert [skip.reason for skip in out.skips] == ["event_gap_filter"]
    assert len(run(make("dip_buy", DIP), bars).entries) == 1


EXIT_CASES = [
    # kind, params, side, closes after the entry session, expected exit reason on the last day
    ("dip_buy", DIP, Side.LONG, [215.0], "close_above_exit_sma"),     # SMA5 = 208.6
    ("dip_buy", DIP, Side.LONG, [181.0], None),                       # SMA5 = 201.8, day 1
    ("dip_buy", DIP, Side.LONG, [181.0, 182.0], None),                # day 2 of 3
    ("dip_buy", DIP, Side.LONG, [181.0, 182.0, 183.0], "max_hold"),   # SMA5 = 188.8, day 3
    ("dip_buy", DIP, Side.LONG, [181.0, 182.0, 195.0], "close_above_exit_sma"),  # both hold
    ("rally_fade", FADE, Side.SHORT, [185.0], "close_below_exit_sma"),
    ("rally_fade", FADE, Side.SHORT, [219.0], None),
    ("rally_fade", FADE, Side.SHORT, [219.0, 218.0, 217.0], "max_hold"),
]


@pytest.mark.parametrize("kind, params, side, after, reason", EXIT_CASES)
def test_rsi_exits(kind, params, side, after, reason):
    base = DROP if side is Side.LONG else JUMP
    bars = {"SPY": frame(base + after)}
    held = lot("SPY", side, day(bars["SPY"], len(base) - 1))
    out = run(make(kind, params, side=side), bars, lots=[held])
    assert out.entries == () and out.skips == ()
    if reason is None:
        assert out.exits == ()
    else:
        (exit_,) = out.exits
        assert (exit_.sleeve, exit_.lot_id, exit_.symbol, exit_.reason) == (
            "rule", held.lot_id, "SPY", reason)
        assert exit_.signal["holding_days"] == len(after)


def test_lot_is_not_closed_on_its_entry_session_and_blocks_a_second_entry():
    bars = {"SPY": frame(DROP)}
    held = lot("SPY", Side.LONG, day(bars["SPY"]))
    assert run(make("dip_buy", DIP), bars, lots=[held]) == SleeveOutput()
    # Close above the 5-day average on the entry session itself: still no exit.
    rising = {"SPY": frame(RISE)}
    held = lot("SPY", Side.LONG, day(rising["SPY"]))
    assert run(make("dip_buy", DIP), rising, lots=[held]) == SleeveOutput()


def test_no_entry_while_the_sleeve_holds_the_symbol_even_when_the_lot_exits_today():
    # A lot opened the session before the drop reaches max_hold on the drop
    # itself, the very session on which the setup fires again.
    bars = {"SPY": frame(DROP)}
    sleeve = make("dip_buy", {**DIP, "max_hold_days": 1})
    assert len(run(sleeve, bars).entries) == 1
    held = lot("SPY", Side.LONG, day(bars["SPY"], -2))
    out = run(sleeve, bars, lots=[held])
    assert [item.reason for item in out.exits] == ["max_hold"]
    assert out.entries == () and out.skips == ()


def test_lots_of_other_sleeves_are_ignored():
    bars = {"SPY": frame(DROP + [215.0])}
    other = lot("SPY", Side.LONG, day(bars["SPY"], -2), sleeve="someone_else")
    assert run(make("dip_buy", DIP), bars, lots=[other]).exits == ()


def test_symbol_without_a_bar_for_the_session_is_left_alone():
    bars = {"SPY": frame(DROP + [215.0])}
    held = lot("SPY", Side.LONG, day(bars["SPY"], -2))
    following = (bars["SPY"].index[-1] + pd.offsets.BDay(1)).date()
    assert run(make("dip_buy", DIP), bars, lots=[held], session=following) == SleeveOutput()
    assert run(make("dip_buy", DIP), {"SPY": frame(DROP)}, session=following) == SleeveOutput()


def test_lot_in_a_symbol_outside_the_universe_is_still_exited_but_never_entered():
    # OLD has left the universe while a lot was open; NEW shows a setup but
    # was never part of the universe.
    bars = {"OLD": frame(DROP + [215.0]), "NEW": frame(RISE[1:] + [220.0, 182.0])}
    assert len(run(make("dip_buy", DIP), {"SPY": bars["NEW"]}).entries) == 1
    held = lot("OLD", Side.LONG, day(bars["OLD"], -2))
    out = run(make("dip_buy", DIP), bars, {"SPY": instrument()}, lots=[held])
    assert [item.symbol for item in out.exits] == ["OLD"]
    assert out.entries == () and out.skips == ()


def test_holding_days_count_bars_not_calendar_days():
    # Entry on a Friday; Monday is holding day 1 although three days passed.
    bars = {"SPY": frame(DROP + [181.0, 182.0, 183.0], start="2023-01-06")}
    entry = day(bars["SPY"], 60)
    assert entry.weekday() == 4
    out = run(make("dip_buy", DIP), bars, lots=[lot("SPY", Side.LONG, entry)])
    assert out.exits[0].signal["holding_days"] == 3.0


# --------------------------------------------------------------------------
# weak_close and strong_close_fade
# --------------------------------------------------------------------------

WEAK = {"ibs_below": 0.25, "max_hold_days": 2}
STRONG = {"ibs_above": 0.75, "trend_sma": 5, "max_hold_days": 2}
IBS_FILTERS = UniverseFilters(min_price=10.0, min_history_bars=5)


def ibs_frame(closes, *, level: float = 100.0) -> pd.DataFrame:
    """Bars with a fixed range of level to level + 4, so IBS = (close - level) / 4."""
    closes = np.asarray(closes, dtype=float)
    return frame(closes, highs=np.full(len(closes), level + 4.0),
                 lows=np.full(len(closes), level))


QUIET = [102.0] * 8          # IBS 0.5


@pytest.mark.parametrize("last_close, expected_strength", [
    (100.5, 0.125),          # IBS 0.125
    (100.0, 0.25),           # IBS 0: close on the low
    (101.0, None),           # IBS exactly 0.25: the rule needs strictly below
    (102.0, None),
])
def test_weak_close_entry(last_close, expected_strength):
    out = run(make("weak_close", WEAK, filters=IBS_FILTERS),
              {"SPY": ibs_frame(QUIET + [last_close])})
    if expected_strength is None:
        assert out == SleeveOutput()
        return
    (entry,) = out.entries
    assert (entry.side, entry.reason) == (Side.LONG, "ibs_below_0.25")
    assert entry.strength == pytest.approx(expected_strength)
    assert entry.signal["ibs"] == pytest.approx(0.25 - expected_strength)


def test_weak_close_trend_filter_applies_only_when_trend_sma_is_positive():
    falling = {"SPY": ibs_frame([103.0] * 8 + [100.5])}       # close below its 5-day average
    assert len(run(make("weak_close", WEAK, filters=IBS_FILTERS), falling).entries) == 1
    assert len(run(make("weak_close", {**WEAK, "trend_sma": 0}, filters=IBS_FILTERS),
                   falling).entries) == 1
    with_trend = make("weak_close", {**WEAK, "trend_sma": 5}, filters=IBS_FILTERS)
    assert run(with_trend, falling) == SleeveOutput()
    # A weak close that is still above the 5-day average: range 100 to 104,
    # closes of 100.2 then 100.9 (IBS 0.225).
    recovering = {"SPY": ibs_frame([100.2] * 8 + [100.9])}
    (entry,) = run(with_trend, recovering).entries
    assert entry.signal["trend_sma"] == pytest.approx((100.2 * 4 + 100.9) / 5)


@pytest.mark.parametrize("last_close, trend_ok, expected_strength", [
    (103.5, True, 0.125),    # IBS 0.875 with the close below the 5-day average
    (103.5, False, None),    # same bar in an uptrend
    (103.0, True, None),     # IBS exactly 0.75
])
def test_strong_close_fade_entry(last_close, trend_ok, expected_strength):
    # The earlier closes sit at 103.8 (below-trend case) or 102 (above-trend case).
    earlier = [103.8] * 8 if trend_ok else [102.0] * 8
    out = run(make("strong_close_fade", STRONG, side=Side.SHORT, filters=IBS_FILTERS),
              {"SPY": ibs_frame(earlier[:-1] + [earlier[-1], last_close])})
    if expected_strength is None:
        assert out.entries == ()
        return
    (entry,) = out.entries
    assert (entry.side, entry.reason) == (Side.SHORT, "ibs_above_0.75")
    assert entry.strength == pytest.approx(expected_strength)


def test_ibs_setup_that_fails_a_gate_becomes_a_skip():
    sleeve = make("strong_close_fade", STRONG, side=Side.SHORT, filters=IBS_FILTERS)
    bars = {"SPY": ibs_frame([103.8] * 8 + [103.5])}
    out = run(sleeve, bars, {"SPY": instrument(shortable=False)})
    assert [(skip.side, skip.reason) for skip in out.skips] == [(Side.SHORT, "not_shortable")]
    weak = make("weak_close", WEAK, filters=UniverseFilters(min_history_bars=50))
    out = run(weak, {"SPY": ibs_frame(QUIET + [100.5])})
    assert [skip.reason for skip in out.skips] == ["short_history"]


W, Q = 100.5, 102.0          # a weak close (signal) and a quiet close (no signal)

ROLLING_EXIT_CASES = [
    # max_hold_days, closes after the entry session, index of the session that exits
    (1, [Q], 1),
    (1, [W, Q], 2),                  # the repeat signal extends the lot by a day
    (1, [W, W, Q], 3),
    (2, [Q, Q], 2),
    (2, [W, Q, Q], 3),
    (2, [Q, W, Q, Q], 4),            # a signal on day 2 restarts the clock
    (3, [Q, Q, W, Q, Q, Q], 6),
]


@pytest.mark.parametrize("max_hold, after, exit_day", ROLLING_EXIT_CASES)
def test_rolling_time_exit(max_hold, after, exit_day):
    sleeve = make("weak_close", {"ibs_below": 0.25, "max_hold_days": max_hold},
                  filters=IBS_FILTERS)
    closes = QUIET + [W] + after
    full = ibs_frame(closes)
    entry = day(full, len(QUIET))
    held = lot("SPY", Side.LONG, entry)
    for step in range(len(after) + 1):
        bars = {"SPY": full.iloc[:len(QUIET) + 1 + step]}
        out = run(sleeve, bars, lots=[held])
        assert out.entries == () and out.skips == ()      # a repeat signal never re-enters
        if step == exit_day:
            (exit_,) = out.exits
            assert exit_.reason == "time_exit"
            assert exit_.signal["sessions_since_signal"] == max_hold
            assert exit_.signal["holding_days"] == step
        else:
            assert out.exits == (), f"unexpected exit on day {step}"


def test_rolling_time_exit_for_the_short_side():
    sleeve = make("strong_close_fade", {**STRONG, "max_hold_days": 1}, side=Side.SHORT,
                  filters=IBS_FILTERS)
    closes = [103.8] * 8 + [103.5, 103.5, 102.0]      # signal, repeat signal, quiet
    full = ibs_frame(closes)
    held = lot("SPY", Side.SHORT, day(full, 8))
    assert run(sleeve, {"SPY": full.iloc[:10]}, lots=[held]).exits == ()
    (exit_,) = run(sleeve, {"SPY": full}, lots=[held]).exits
    assert exit_.reason == "time_exit"


def test_signals_before_the_entry_do_not_shorten_or_extend_the_hold():
    sleeve = make("weak_close", {"ibs_below": 0.25, "max_hold_days": 2}, filters=IBS_FILTERS)
    full = ibs_frame(QUIET + [W, W, Q, Q])
    held = lot("SPY", Side.LONG, day(full, len(QUIET) + 1))   # entered on the second signal
    assert run(sleeve, {"SPY": full.iloc[:-1]}, lots=[held]).exits == ()
    assert len(run(sleeve, {"SPY": full}, lots=[held]).exits) == 1


# --------------------------------------------------------------------------
# xs_reversal
# --------------------------------------------------------------------------

XS = {"lookback_days": 5, "names_per_side": 2, "sector_neutral": 0}
XS_FILTERS = UniverseFilters(min_price=10.0, min_dollar_volume_20d=1_000_000.0,
                             min_history_bars=20)
# Lookback returns in per cent by sector.
RETURNS = {"A1": -5.0, "A2": -4.0, "A3": 2.0, "A4": 6.0,
           "B1": -1.0, "B2": 0.0, "B3": 1.0, "B4": 3.0}
MONDAY_BARS = 26             # 2023-01-02 is a Monday; 26 business days end on Monday 02-06


def xs_setup(returns: dict[str, float] = RETURNS, *, n: int = MONDAY_BARS):
    """Flat closes of 100 with a final close of 100 * (1 + r): lookback return r."""
    bars = {symbol: frame([100.0] * (n - 1) + [100.0 + value])
            for symbol, value in returns.items()}
    instruments = {symbol: instrument(symbol, Group.STOCK, sector=symbol[0])
                   for symbol in returns}
    return bars, instruments


def xs_sleeve(**params):
    return make("xs_reversal", {**XS, **params}, groups=(Group.STOCK,), filters=XS_FILTERS)


def picks(out: SleeveOutput) -> dict[str, list[str]]:
    return {"long": [item.symbol for item in out.entries if item.side is Side.LONG],
            "short": [item.symbol for item in out.entries if item.side is Side.SHORT]}


def test_xs_reversal_buys_the_weakest_and_shorts_the_strongest_on_a_monday():
    bars, instruments = xs_setup()
    assert day(bars["A1"]).weekday() == 0
    out = run(xs_sleeve(), bars, instruments)
    assert picks(out) == {"long": ["A1", "A2"], "short": ["A4", "B4"]}
    assert {item.reason for item in out.entries} == {"xs_loser", "xs_winner"}
    values = np.array(list(RETURNS.values())) / 100.0
    expected = abs((-0.05 - values.mean()) / values.std())
    a1 = out.entries[0]
    assert a1.strength == pytest.approx(expected)
    assert a1.signal["lookback_return"] == pytest.approx(-0.05)
    assert out.exits == () and out.skips == ()


def test_xs_reversal_only_acts_on_the_first_session_of_an_iso_week():
    bars, instruments = xs_setup(n=MONDAY_BARS + 1)       # ends on a Tuesday
    assert run(xs_sleeve(), bars, instruments) == SleeveOutput()
    # A Tuesday is the first session of its week when Monday was a holiday.
    holiday = {symbol: df.drop(df.index[-2]) for symbol, df in bars.items()}
    assert len(run(xs_sleeve(), holiday, instruments).entries) == 4


def test_xs_reversal_sector_neutral_takes_names_round_robin_across_sectors():
    bars, instruments = xs_setup()
    out = run(xs_sleeve(sector_neutral=1), bars, instruments)
    # One name per sector and side; within a round the more extreme z-score
    # comes first (B1 at -1.18 before A1 at -1.06, B4 at 1.52 before A4 at 1.39).
    assert picks(out) == {"long": ["B1", "A1"], "short": ["B4", "A4"]}
    # Three a side: the second round offers A2 (z -0.83) and B2 (z -0.51);
    # the more extreme one is taken.
    out = run(xs_sleeve(sector_neutral=1, names_per_side=3), bars, instruments)
    assert picks(out) == {"long": ["B1", "A1", "A2"], "short": ["B4", "A4", "A3"]}
    a_values = np.array([-0.05, -0.04, 0.02, 0.06])
    strength = {item.symbol: item.strength for item in out.entries}
    assert strength["A2"] == pytest.approx(abs((-0.04 - a_values.mean()) / a_values.std()))


def test_xs_reversal_never_puts_a_name_on_both_sides():
    bars, instruments = xs_setup({"A1": -1.0, "A2": 1.0, "A3": 2.0})
    out = run(xs_sleeve(names_per_side=3), bars, instruments)
    assert picks(out) == {"long": ["A1"], "short": ["A3"]}
    solo_bars, solo_instruments = xs_setup({"A1": -1.0})
    assert run(xs_sleeve(), solo_bars, solo_instruments) == SleeveOutput()


def test_xs_reversal_pool_excludes_ineligible_names_without_a_skip():
    bars, instruments = xs_setup()
    bars["A1"] = bars["A1"] * 0.05                       # price about 5: below min_price
    bars["A4"] = bars["A4"].iloc[-10:]                   # too little history for a return
    instruments["B4"] = instrument("B4", Group.STOCK, "B", tradable=False)
    out = run(xs_sleeve(), bars, instruments)
    assert picks(out) == {"long": ["A2", "B1"], "short": ["A3", "B3"]}
    assert out.skips == ()


def test_xs_reversal_short_pick_that_cannot_be_borrowed_becomes_a_skip():
    bars, instruments = xs_setup()
    instruments["A4"] = instrument("A4", Group.STOCK, "A", shortable=False)
    instruments["B4"] = instrument("B4", Group.STOCK, "B", easy_to_borrow=False)
    out = run(xs_sleeve(), bars, instruments)
    assert picks(out) == {"long": ["A1", "A2"], "short": []}
    assert [(skip.symbol, skip.side, skip.reason) for skip in out.skips] == [
        ("A4", Side.SHORT, "not_shortable"), ("B4", Side.SHORT, "not_easy_to_borrow")]


def test_xs_reversal_event_gap_filter_skips_a_shocked_pick():
    bars, instruments = xs_setup()
    # A1's 5% drop comes on 3 times its usual volume; earlier closes wobble
    # slightly so that the 20-session baseline move is not zero.
    wobble = [100.0 + 0.1 * (i % 2) for i in range(MONDAY_BARS - 6)] + [100.0] * 5 + [95.0]
    bars["A1"] = frame(wobble, volumes=[1e6] * (MONDAY_BARS - 1) + [3e6])
    sleeve = make("xs_reversal", XS, groups=(Group.STOCK,), filters=XS_FILTERS,
                  event_gap_filter=True)
    out = run(sleeve, bars, instruments)
    assert [(skip.symbol, skip.reason) for skip in out.skips] == [("A1", "event_gap_filter")]
    assert picks(out) == {"long": ["A2"], "short": ["A4", "B4"]}


def test_xs_reversal_weekly_rebalance_holds_reselected_names_and_exits_the_rest():
    bars, instruments = xs_setup()
    monday = day(bars["A1"])
    last_week = day(bars["A1"], -6)
    lots = [
        lot("A1", Side.LONG, last_week),      # selected long again: held
        lot("B2", Side.LONG, last_week),      # no longer selected: exit
        lot("A4", Side.LONG, last_week),      # selected on the other side: exit, no entry
        lot("B4", Side.SHORT, monday),        # opened this week (a same-day rerun): untouched
    ]
    out = run(xs_sleeve(), bars, instruments, lots=lots)
    assert sorted((item.symbol, item.reason) for item in out.exits) == [
        ("A4", "weekly_rebalance"), ("B2", "weekly_rebalance")]
    assert picks(out) == {"long": ["A2"], "short": []}
    assert out.skips == ()


def test_xs_reversal_no_exits_mid_week_and_none_for_a_symbol_without_a_bar():
    bars, instruments = xs_setup(n=MONDAY_BARS + 1)       # Tuesday
    held = lot("B2", Side.LONG, day(bars["B2"], -7))
    assert run(xs_sleeve(), bars, instruments, lots=[held]) == SleeveOutput()
    bars, instruments = xs_setup()
    bars["B2"] = bars["B2"].iloc[:-1]                     # no bar on the rebalance day
    out = run(xs_sleeve(), bars, instruments, lots=[lot("B2", Side.LONG, day(bars["B2"], -5))],
              session=day(bars["A1"]))
    assert out.exits == ()


def test_xs_reversal_one_stock_returning_from_a_halt_does_not_trigger_a_rebalance():
    bars, instruments = xs_setup(n=MONDAY_BARS + 1)       # Tuesday
    bars["A1"] = bars["A1"].drop(bars["A1"].index[-2])    # A1 missed Monday
    assert run(xs_sleeve(), bars, instruments) == SleeveOutput()


# --------------------------------------------------------------------------
# Indicator cache
# --------------------------------------------------------------------------

def test_rewriting_the_provisional_last_bar_in_place_is_noticed():
    bars = {"SPY": frame(RISE + [217.0])}
    sleeve = make("dip_buy", DIP)
    assert run(sleeve, bars) == SleeveOutput()                # RSI 66.7: no setup
    for column in ("open", "close"):
        bars["SPY"].iloc[-1, bars["SPY"].columns.get_loc(column)] = 180.0
    (entry,) = run(sleeve, bars).entries                      # same frame object, new bar
    assert entry.signal["close"] == 180.0 and entry.signal["rsi"] == pytest.approx(5.0)


def test_cache_entries_are_released_with_their_frames():
    import gc

    from book.sleeves import base

    sleeve = make("dip_buy", DIP)
    gc.collect()
    before = len(base._CACHE)
    bars = {"SPY": frame(DROP), "QQQ": frame(DROP)}
    run(sleeve, bars, {"SPY": instrument("SPY"), "QQQ": instrument("QQQ")})
    assert len(base._CACHE) == before + 2
    del bars
    gc.collect()
    assert len(base._CACHE) == before


# --------------------------------------------------------------------------
# Purity: determinism and no look-ahead
# --------------------------------------------------------------------------

def random_bars(rng: np.random.Generator, n: int = 400) -> pd.DataFrame:
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.02, n)))
    spread = close * rng.uniform(0.002, 0.03, n)
    low = close - spread * rng.uniform(0.0, 1.0, n)
    return frame(close, highs=low + spread, lows=low, volumes=rng.uniform(5e5, 5e6, n))


def all_sleeves():
    filters = UniverseFilters(min_price=5.0, min_dollar_volume_20d=1e6, min_history_bars=60)
    stock = (Group.STOCK,)
    return [
        make("dip_buy", {**DIP, "rsi_below": 25}, groups=stock, filters=filters,
             event_gap_filter=True),
        make("rally_fade", {**FADE, "rsi_above": 75}, side=Side.SHORT, groups=stock,
             filters=filters),
        make("weak_close", {"ibs_below": 0.3, "max_hold_days": 2, "trend_sma": 20},
             groups=stock, filters=filters),
        make("strong_close_fade", {"ibs_above": 0.7, "trend_sma": 20, "max_hold_days": 2},
             side=Side.SHORT, groups=stock, filters=filters),
        make("xs_reversal", {**XS, "sector_neutral": 1}, groups=stock, filters=filters),
    ]


def test_sleeves_do_not_look_ahead_and_do_not_depend_on_input_order():
    rng = np.random.default_rng(11)
    symbols = [f"S{i:02d}" for i in range(12)]
    bars = {symbol: random_bars(rng) for symbol in symbols}
    instruments = {symbol: instrument(symbol, Group.STOCK, sector="AB"[i % 2])
                   for i, symbol in enumerate(symbols)}
    index = bars[symbols[0]].index
    shuffler = random.Random(3)
    seen = 0
    for sleeve in all_sleeves():
        for pos in range(300, 400, 7):
            session = index[pos].date()
            entry = index[pos - 3].date()
            lots = [lot(symbol, side, entry)
                    for symbol, side in (("S00", Side.LONG), ("S01", Side.SHORT))]
            full = sleeve.evaluate(SleeveContext(session, bars, instruments, tuple(lots)))
            cut = {symbol: df.iloc[:pos + 1] for symbol, df in bars.items()}
            order = list(symbols)
            shuffler.shuffle(order)
            shuffled = sleeve.evaluate(SleeveContext(
                session, {symbol: cut[symbol] for symbol in order},
                {symbol: instruments[symbol] for symbol in order}, tuple(reversed(lots))))
            assert shuffled == full
            seen += len(full.entries) + len(full.exits) + len(full.skips)
    assert seen > 50            # the comparison covered real decisions
