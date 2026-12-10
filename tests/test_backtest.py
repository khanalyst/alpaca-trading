"""Backtest engine, its summary, and the public-data parser (no network)."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from datetime import date

import numpy as np
import pandas as pd
import pytest

from book import public_data
from book.backtest import TRADE_COLUMNS, BacktestResult, run_backtest, summarise
from book.config import from_mapping
from book.models import Action, Side
from book.stats import cluster_t

START = "2023-01-02"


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


def config(sleeves: list[dict], *, index_etfs=("SPY",), stocks: dict | None = None,
           min_history: int = 55, portfolio: dict | None = None):
    raw = {"universe": {"index_etfs": list(index_etfs), "stocks_file": None,
                        "stocks": stocks or {},
                        "filters": {"min_price": 5.0, "min_dollar_volume_20d": 1_000_000.0,
                                    "min_history_bars": min_history}},
           "sleeves": sleeves}
    if portfolio:
        raw["portfolio"] = portfolio
    return from_mapping(raw)


DIP = {"name": "dip", "kind": "dip_buy", "side": "long", "groups": ["index_etf"], "priority": 10,
       "params": {"rsi_period": 2, "rsi_below": 10, "trend_sma": 50, "exit_sma": 5,
                  "max_hold_days": 3}}
# Sixty sessions rising by 2 a day, a drop to 180 (RSI(2) = 5, still above the
# 50-day average), then a recovery to 215, which is above the 5-day average.
RISE = [100.0 + 2 * i for i in range(60)]
STORY = RISE + [180.0, 215.0, 216.0]


def span(bars: pd.DataFrame) -> dict:
    return {"start": bars.index[0].date(), "end": bars.index[-1].date()}


# --------------------------------------------------------------------------
# A hand-checkable run
# --------------------------------------------------------------------------

def test_single_trade_matches_hand_computed_fills_costs_and_equity():
    bars = {"SPY": frame(STORY)}
    result = run_backtest(config([DIP]), bars, **span(bars["SPY"]))
    entry_day, exit_day = bars["SPY"].index[60], bars["SPY"].index[61]

    # 10% of 100,000 at 180 is 55 shares; fills pay 2 bps each way.
    buy, sell = 180.0 * 1.0002, 215.0 * 0.9998
    assert list(result.trades.columns) == list(TRADE_COLUMNS)
    (trade,) = result.trades.to_dict("records")
    assert (trade["sleeve"], trade["symbol"], trade["group"], trade["side"]) == (
        "dip", "SPY", "index_etf", "long")
    assert trade["qty"] == 55
    assert (trade["entry_date"], trade["exit_date"]) == (entry_day.date(), exit_day.date())
    assert trade["entry_price"] == pytest.approx(buy)
    assert trade["exit_price"] == pytest.approx(sell)
    assert trade["holding_days"] == 1
    assert trade["exit_reason"] == "close_above_exit_sma"
    assert trade["pnl"] == pytest.approx(55 * (sell - buy))
    assert trade["pnl_bps"] == pytest.approx((sell / buy - 1) * 1e4)
    assert trade["benchmark_bps"] == pytest.approx((215.0 / 180.0 - 1) * 1e4)
    assert trade["excess_bps"] == pytest.approx(trade["pnl_bps"] - trade["benchmark_bps"])

    equity = result.equity
    assert equity.index.equals(bars["SPY"].index)
    assert (equity.iloc[:60] == 100_000.0).all()
    assert equity.loc[entry_day] == pytest.approx(100_000.0 - 55 * (buy - 180.0))
    assert equity.loc[exit_day] == pytest.approx(100_000.0 + 55 * (sell - buy))
    assert equity.iloc[-1] == equity.loc[exit_day]
    assert result.exposure.loc[entry_day, "long"] == pytest.approx(
        55 * 180.0 / equity.loc[entry_day])
    assert result.exposure.loc[exit_day].tolist() == [0.0, 0.0]
    assert result.open_lots == []

    actions = [(day, d.action, d.qty, d.reason) for day, d in result.decisions]
    assert actions == [(entry_day.date(), Action.ENTER_LONG, 55, "rsi2_below_10"),
                       (exit_day.date(), Action.EXIT, 55, "close_above_exit_sma")]


def test_cost_multiplier_scales_the_assumed_cost_and_zero_removes_it():
    bars = {"SPY": frame(STORY)}
    free = run_backtest(config([DIP]), bars, cost_multiplier=0.0, **span(bars["SPY"]))
    (trade,) = free.trades.to_dict("records")
    assert trade["pnl"] == pytest.approx(55 * 35.0)
    assert trade["excess_bps"] == pytest.approx(0.0)        # SPY is its own benchmark
    double = run_backtest(config([DIP]), bars, cost_multiplier=2.0, **span(bars["SPY"]))
    assert double.trades["entry_price"].iloc[0] == pytest.approx(180.0 * 1.0004)
    assert double.trades["exit_price"].iloc[0] == pytest.approx(215.0 * 0.9996)


def test_measured_costs_replace_the_assumption_by_symbol_then_by_group():
    bars = {"SPY": frame(STORY)}
    by_symbol = run_backtest(config([DIP]), bars, one_way_costs={"SPY": 10.0, "index_etf": 1.0},
                             **span(bars["SPY"]))
    assert by_symbol.trades["entry_price"].iloc[0] == pytest.approx(180.0 * 1.001)
    by_group = run_backtest(config([DIP]), bars, one_way_costs={"index_etf": 5.0},
                            **span(bars["SPY"]))
    assert by_group.trades["exit_price"].iloc[0] == pytest.approx(215.0 * 0.9995)


def test_lot_still_open_at_the_end_is_reported_and_marked_to_market():
    bars = {"SPY": frame(STORY[:61] + [181.0])}
    result = run_backtest(config([DIP]), bars, **span(bars["SPY"]))
    assert result.trades.empty
    (held,) = result.open_lots
    assert (held.symbol, held.side, held.qty, held.is_open) == ("SPY", Side.LONG, 55, True)
    assert held.benchmark_entry_price == 180.0
    assert result.equity.iloc[-1] == pytest.approx(100_000.0 + 55 * (181.0 - 180.0 * 1.0002))


def test_sessions_follow_the_benchmark_calendar_inside_start_and_end():
    bars = {"SPY": frame(STORY)}
    index = bars["SPY"].index
    result = run_backtest(config([DIP]), bars, start=index[58].date(), end=index[61].date())
    assert result.equity.index.equals(index[58:62])
    assert len(result.trades) == 1          # earlier bars still serve as indicator history
    with pytest.raises(ValueError):
        run_backtest(config([DIP]), {"QQQ": bars["SPY"]}, **span(bars["SPY"]))


def test_symbol_without_a_bar_keeps_its_last_price_and_trades_a_day_later():
    spy = frame(STORY + [217.0])
    qqq = frame(STORY + [217.0]).drop(spy.index[61])        # QQQ misses its exit session
    bars = {"SPY": spy, "QQQ": qqq}
    cfg = config([DIP], index_etfs=("SPY", "QQQ"))
    result = run_backtest(cfg, bars, cost_multiplier=0.0, **span(spy))
    trades = result.trades.set_index("symbol")
    assert trades.loc["SPY", "exit_date"] == spy.index[61].date()
    assert trades.loc["QQQ", "exit_date"] == spy.index[62].date()
    assert trades.loc["QQQ", "exit_price"] == 216.0
    assert trades.loc["QQQ", "holding_days"] == 2           # counted in benchmark sessions
    # On the missing session QQQ is still valued at 180, its last close.
    assert result.equity.loc[spy.index[61]] == pytest.approx(100_000.0 + 55 * 35.0)
    assert result.equity.iloc[-1] == pytest.approx(100_000.0 + 55 * 35.0 + 55 * 36.0)


# --------------------------------------------------------------------------
# Netting between sleeves
# --------------------------------------------------------------------------

def weak(name: str, below: float, priority: int) -> dict:
    return {"name": name, "kind": "weak_close", "side": "long", "groups": ["index_etf"],
            "priority": priority, "params": {"ibs_below": below, "max_hold_days": 1}}


def ibs_bars(positions: list[float], close: float = 100.0) -> pd.DataFrame:
    """Flat closes; the day's range is placed so that IBS takes the given values."""
    closes = np.full(len(positions), close)
    lows = closes - 4.0 * np.asarray(positions)
    return frame(closes, highs=lows + 4.0, lows=lows)


def test_exit_and_entry_of_equal_size_cross_internally_without_an_order():
    # Day 10: IBS 0.1, the tight sleeve buys (the loose one is refused by the
    # per-symbol cap).  Day 11: IBS 0.5, the tight sleeve's lot times out while
    # the loose sleeve (IBS < 0.6) buys the same number of shares: no order.
    bars = {"SPY": ibs_bars([0.9] * 10 + [0.1, 0.5, 0.9, 0.9])}
    cfg = config([weak("tight", 0.25, 10), weak("loose", 0.6, 20)], min_history=5)
    result = run_backtest(cfg, bars, cost_multiplier=0.0, **span(bars["SPY"]))
    index = bars["SPY"].index
    by_day: dict = {}
    for day, decision in result.decisions:
        by_day.setdefault(day, []).append((decision.sleeve, decision.action, decision.qty,
                                           decision.reason))
    assert by_day[index[10].date()] == [("tight", Action.ENTER_LONG, 100, "ibs_below_0.25"),
                                        ("loose", Action.SKIP, 0, "cap_per_symbol")]
    assert by_day[index[11].date()] == [("tight", Action.EXIT, 100, "time_exit"),
                                        ("loose", Action.ENTER_LONG, 100, "ibs_below_0.6")]
    assert by_day[index[12].date()] == [("loose", Action.EXIT, 100, "time_exit")]
    trades = result.trades.set_index("sleeve")
    assert trades.loc["tight", "exit_price"] == 100.0
    assert trades.loc["loose", "entry_price"] == 100.0
    assert trades.loc["loose", "entry_date"] == index[11].date()
    assert (result.equity == 100_000.0).all()


def test_partial_cross_fills_only_the_net_quantity_at_the_broker():
    # As above with costs, and the price doubles overnight: the loose sleeve
    # wants 54 shares while the tight sleeve sells 100, so the order sells 46.
    bars = {"SPY": ibs_bars([0.9] * 10 + [0.1, 0.5, 0.9, 0.9])}
    bars["SPY"].iloc[11:] = bars["SPY"].iloc[11:] * 2.0
    bars["SPY"]["volume"] = 1_000_000.0
    cfg = config([weak("tight", 0.25, 10), weak("loose", 0.6, 20)], min_history=5)
    result = run_backtest(cfg, bars, **span(bars["SPY"]))
    index = bars["SPY"].index
    day_11 = [d for day, d in result.decisions if day == index[11].date()]
    assert [(d.sleeve, d.action, d.qty) for d in day_11] == [
        ("tight", Action.EXIT, 100), ("loose", Action.ENTER_LONG, 54)]
    trades = result.trades.set_index("sleeve")
    # The tight lot paid 2 bps to get in.  On the way out 54 shares cross at
    # the close of 200 and the other 46 are sold at 200 less 2 bps.
    assert trades.loc["tight", "entry_price"] == pytest.approx(100.02)
    assert trades.loc["tight", "exit_price"] == pytest.approx(
        (54 * 200.0 + 46 * 200.0 * 0.9998) / 100)
    assert trades.loc["loose", "entry_price"] == 200.0
    gain = 100 * (trades.loc["tight", "exit_price"] - 100.02)
    assert result.equity.loc[index[11]] == pytest.approx(100_000.0 + gain)


# --------------------------------------------------------------------------
# No look-ahead
# --------------------------------------------------------------------------

def random_market(seed: int, sessions: int = 420) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    bars = {}
    for symbol in ("SPY", "QQQ", "XLF", "S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8"):
        close = 80.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.02, sessions)))
        spread = close * rng.uniform(0.004, 0.04, sessions)
        low = close - spread * rng.uniform(0.0, 1.0, sessions)
        bars[symbol] = frame(close, highs=low + spread, lows=low,
                             volumes=rng.uniform(5e5, 5e6, sessions))
    bars["S8"] = bars["S8"].drop(bars["S8"].index[[150, 151, 300]])     # a few halts
    return bars


def every_rule_config():
    etf, stock = ["index_etf", "sector_etf"], ["stock"]
    sleeves = [
        {"name": "dip", "kind": "dip_buy", "side": "long", "groups": etf + stock, "priority": 10,
         "event_gap_filter": True,
         "params": {"rsi_period": 2, "rsi_below": 20, "trend_sma": 50, "exit_sma": 5,
                    "max_hold_days": 5}},
        {"name": "weak", "kind": "weak_close", "side": "long", "groups": etf, "priority": 20,
         "params": {"ibs_below": 0.2, "max_hold_days": 2}},
        {"name": "fade", "kind": "rally_fade", "side": "short", "groups": etf + stock,
         "priority": 30, "size_multiplier": 0.5,
         "params": {"rsi_period": 2, "rsi_above": 80, "trend_sma": 50, "exit_sma": 5,
                    "max_hold_days": 5}},
        {"name": "xs", "kind": "xs_reversal", "side": "long", "groups": stock, "priority": 50,
         "params": {"lookback_days": 5, "names_per_side": 2, "sector_neutral": 1}},
    ]
    stocks = {f"S{i}": ("Tech" if i % 2 else "Energy") for i in range(1, 9)}
    return from_mapping({
        "universe": {"index_etfs": ["SPY", "QQQ"], "sector_etfs": {"XLF": "Financials"},
                     "stocks_file": None, "stocks": stocks,
                     "filters": {"min_price": 5.0, "min_dollar_volume_20d": 1_000_000.0,
                                 "min_history_bars": 60}},
        "sleeves": sleeves})


def test_backtest_does_not_look_ahead():
    bars = random_market(21)
    cfg = every_rule_config()
    index = bars["SPY"].index
    start, cut, end = index[100].date(), index[330].date(), index[-1].date()
    full = run_backtest(cfg, bars, start=start, end=end)

    # The same run on input that stops at the cut must reach the same decisions.
    truncated = {symbol: df.loc[:pd.Timestamp(cut)] for symbol, df in bars.items()}
    early = run_backtest(cfg, truncated, start=start, end=cut)
    # And so must a run whose future has been replaced by different prices.
    other = random_market(99)
    rewritten = {symbol: pd.concat([df.loc[:pd.Timestamp(cut)],
                                    other[symbol].loc[pd.Timestamp(cut):].iloc[1:] * 3.0])
                 for symbol, df in bars.items()}
    altered = run_backtest(cfg, rewritten, start=start, end=end)

    expected = [(day, decision) for day, decision in full.decisions if day <= cut]
    assert early.decisions == expected
    assert [(day, decision) for day, decision in altered.decisions if day <= cut] == expected
    pd.testing.assert_series_equal(early.equity, full.equity.loc[:pd.Timestamp(cut)])
    closed_early = full.trades[full.trades["exit_date"] <= cut].reset_index(drop=True)
    pd.testing.assert_frame_equal(early.trades, closed_early)

    # The comparison is meaningful: every sleeve traded, on both sides, and
    # decisions kept coming after the cut.
    assert set(full.trades["sleeve"]) == {"dip", "weak", "fade", "xs"}
    assert set(full.trades["side"]) == {"long", "short"}
    assert len(expected) > 200 and len(full.decisions) > len(expected)
    assert altered.decisions != full.decisions


def test_backtest_is_deterministic_and_keeps_the_books_balanced():
    bars = random_market(5)
    cfg = every_rule_config()
    index = bars["SPY"].index
    first = run_backtest(cfg, bars, start=index[100].date(), end=index[-1].date())
    again = run_backtest(cfg, dict(reversed(list(bars.items()))), start=index[100].date(),
                         end=index[-1].date())
    assert again.decisions == first.decisions
    pd.testing.assert_series_equal(again.equity, first.equity)
    # Realised P&L plus the open lots' unrealised P&L explains the equity change.
    last = {symbol: df["close"].iloc[-1] for symbol, df in bars.items()}
    unrealised = sum(lot.signed_qty * (last[lot.symbol] - lot.entry_price)
                     for lot in first.open_lots)
    assert first.equity.iloc[-1] - 100_000.0 == pytest.approx(
        first.trades["pnl"].sum() + unrealised)
    # No sleeve ever holds two lots in one symbol, and exposure respects the caps.
    assert (first.exposure["long"] <= 0.60 * 1.02).all()
    assert (first.exposure["short"] <= 0.30 * 1.02).all()
    assert (first.trades["holding_days"] >= 1).all()


# --------------------------------------------------------------------------
# summarise
# --------------------------------------------------------------------------

def test_summarise_hand_checked_figures():
    index = pd.to_datetime(["2023-12-28", "2023-12-29", "2024-01-02", "2024-01-03"])
    equity = pd.Series([110.0, 99.0, 108.9, 108.9], index=index)
    trades = pd.DataFrame([
        {"sleeve": "a", "entry_date": date(2023, 12, 28), "pnl": 5.0, "pnl_bps": 100.0,
         "excess_bps": 60.0},
        {"sleeve": "a", "entry_date": date(2023, 12, 29), "pnl": -1.0, "pnl_bps": -20.0,
         "excess_bps": -40.0},
        {"sleeve": "a", "entry_date": date(2024, 1, 2), "pnl": 2.0, "pnl_bps": 10.0,
         "excess_bps": 40.0},
        {"sleeve": "b", "entry_date": date(2024, 1, 3), "pnl": 1.0, "pnl_bps": 7.0,
         "excess_bps": 3.0},
    ])
    exposure = pd.DataFrame({"long": [0.2, 0.4, 0.0, 0.2], "short": [0.1, 0.0, 0.1, 0.0]},
                            index=index)
    result = BacktestResult(trades, equity, exposure, [], [], initial_equity=100.0)
    benchmark = pd.Series([50.0, 51.0, 50.0, 52.0, 52.0],
                          index=pd.to_datetime(["2023-12-27", *index]))
    out = summarise(result, benchmark)

    returns = np.array([0.10, -0.10, 0.10, 0.0])
    years = 4 / 252
    assert out["sessions"] == 4 and out["final_equity"] == 108.9
    assert (out["start"], out["end"]) == ("2023-12-28", "2024-01-03")
    assert out["cagr"] == pytest.approx(1.089 ** (1 / years) - 1)
    assert out["annual_vol"] == pytest.approx(returns.std(ddof=1) * math.sqrt(252))
    assert out["sharpe"] == pytest.approx(
        returns.mean() / returns.std(ddof=1) * math.sqrt(252))
    assert out["max_drawdown"] == pytest.approx(-0.10)
    # 2023: 1.10 * 0.90 - 1 = -1%; 2024: +10%.
    assert out["worst_year"] == 2023 and out["worst_year_return"] == pytest.approx(-0.01)
    assert out["trades"] == 4 and out["trades_per_year"] == pytest.approx(4 / years)
    assert out["avg_long_exposure"] == pytest.approx(0.2)
    assert out["avg_short_exposure"] == pytest.approx(0.05)
    assert out["avg_gross_exposure"] == pytest.approx(0.25)
    market = np.array([0.02, 50 / 51 - 1, 0.04, 0.0])
    slope, intercept = np.polyfit(market, returns, 1)
    assert out["beta"] == pytest.approx(slope)
    assert out["alpha_annual"] == pytest.approx(intercept * 252)
    assert math.isfinite(out["alpha_t"])

    a = out["sleeves"]["a"]
    # The first two trades share ISO week 2023-52; the third is in 2024-01.
    # Mean 30; residual sums per week are 20 and -20, so the variance is
    # 2 * 800 / 9 and t = 30 / 13.33 = 2.25.
    assert (a["n"], a["weeks"]) == (3, 2)
    assert a["mean_pnl_bps"] == pytest.approx(30.0)
    assert a["t"] == pytest.approx(30.0 / math.sqrt(1600.0 / 9.0))
    assert a["win_rate"] == pytest.approx(2 / 3)
    assert a["mean_excess_bps"] == pytest.approx(20.0)
    assert a["excess_t"] == pytest.approx(cluster_t([60.0, -40.0, 40.0], [0, 0, 1])[1])
    assert a["excess_t"] == pytest.approx(1.5)
    assert out["sleeves"]["b"]["n"] == 1 and math.isnan(out["sleeves"]["b"]["t"])


def test_summarise_drawdown_counts_from_the_initial_equity_and_handles_empty_runs():
    index = pd.bdate_range("2024-03-01", periods=3)
    losing = BacktestResult(pd.DataFrame(columns=list(TRADE_COLUMNS)),
                            pd.Series([95.0, 90.0, 92.0], index=index),
                            pd.DataFrame({"long": 0.0, "short": 0.0}, index=index), [], [],
                            initial_equity=100.0)
    out = summarise(losing, pd.Series([1.0, 1.0, 1.0], index=index))
    assert out["max_drawdown"] == pytest.approx(-0.10)
    assert out["trades"] == 0 and out["sleeves"] == {}
    empty = BacktestResult(pd.DataFrame(columns=list(TRADE_COLUMNS)), pd.Series(dtype=float),
                           pd.DataFrame(columns=["long", "short"]), [], [], 100.0)
    assert summarise(empty, pd.Series(dtype=float)) == {"sessions": 0, "trades": 0,
                                                        "sleeves": {}}


def test_summarise_runs_on_a_real_backtest_result():
    bars = random_market(8)
    index = bars["SPY"].index
    result = run_backtest(every_rule_config(), bars, start=index[100].date(),
                          end=index[-1].date())
    out = summarise(result, bars["SPY"]["close"])
    assert out["sessions"] == len(index) - 100
    assert out["trades"] == len(result.trades) == sum(s["n"] for s in out["sleeves"].values())
    assert -1.0 < out["max_drawdown"] <= 0.0
    assert all(math.isfinite(out[key]) for key in ("cagr", "annual_vol", "sharpe", "beta",
                                                   "alpha_annual", "alpha_t"))
    json.dumps(out)       # plain numbers and strings only


# --------------------------------------------------------------------------
# Public data (parser and cache; the network is never touched)
# --------------------------------------------------------------------------

def stamp(day: str, hour: int = 14, minute: int = 30) -> int:
    return int(pd.Timestamp(f"{day} {hour:02d}:{minute:02d}", tz="UTC").timestamp())


PAYLOAD = {
    "meta": {"symbol": "TEST"},
    "timestamp": [stamp("2024-01-02"), stamp("2024-01-03"), stamp("2024-01-04"),
                  stamp("2024-07-05", 13), stamp("2024-07-05", 20, 0)],
    "indicators": {
        "quote": [{"open": [10.0, 20.0, None, 40.0, 41.0],
                   "high": [12.0, 22.0, None, 44.0, 45.0],
                   "low": [9.0, 18.0, None, 39.0, 40.0],
                   "close": [11.0, 20.0, None, 42.0, 43.0],
                   "volume": [1000, 2000, None, 4000, 4100]}],
        "adjclose": [{"adjclose": [5.5, 19.0, None, 42.0, 43.0]}],
    },
}


def test_parse_chart_adjusts_prices_drops_gaps_and_keeps_the_last_duplicate():
    bars = public_data.parse_chart(PAYLOAD)
    assert list(bars.columns) == ["open", "high", "low", "close", "volume", "raw_close",
                                  "split_factor"]
    assert bars.index.tolist() == [pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03"),
                                   pd.Timestamp("2024-07-05")]
    assert bars.index.tz is None and bars.index.is_monotonic_increasing
    # Factor 0.5 on the first row, 0.95 on the second; volume is left alone.
    # Without split events the traded price is the source's close, not the
    # dividend-adjusted one.
    assert bars.iloc[0].tolist() == pytest.approx([5.0, 6.0, 4.5, 5.5, 1000.0, 11.0, 1.0])
    assert bars.iloc[1].tolist() == pytest.approx([19.0, 20.9, 17.1, 19.0, 2000.0, 20.0, 1.0])
    assert bars.iloc[2].tolist() == pytest.approx([41.0, 45.0, 40.0, 43.0, 4100.0, 43.0, 1.0])
    assert all(dtype == float for dtype in bars.dtypes)
    wrapped = public_data.parse_chart({"chart": {"result": [PAYLOAD], "error": None}})
    pd.testing.assert_frame_equal(wrapped, bars)


def test_parse_chart_uses_new_york_session_dates():
    # 01:00 UTC on 9 January is still the evening of 8 January in New York.
    payload = {"timestamp": [stamp("2024-01-09", 1, 0)],
               "indicators": {"quote": [{"open": [1.0], "high": [1.0], "low": [1.0],
                                         "close": [1.0], "volume": [5]}]}}
    bars = public_data.parse_chart(payload)
    assert bars.index.tolist() == [pd.Timestamp("2024-01-08")]
    assert bars["close"].iloc[0] == 1.0            # no adjclose block: prices as reported


def split_payload(splits: list[tuple[str, float, float]]) -> dict:
    """Four sessions at a source close of 10 (split-adjusted), dividends at
    90% of it, and the given (effective day, numerator, denominator) splits."""
    days = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
    return {"timestamp": [stamp(day) for day in days],
            "events": {"splits": {str(stamp(day)): {"date": stamp(day), "numerator": num,
                                                     "denominator": den,
                                                     "splitRatio": f"{num:g}:{den:g}"}
                                  for day, num, den in splits}},
            "indicators": {"quote": [{"open": [10.0] * 4, "high": [10.0] * 4, "low": [10.0] * 4,
                                      "close": [10.0] * 4, "volume": [300.0] * 4}],
                           "adjclose": [{"adjclose": [9.0] * 4}]}}


def test_parse_chart_rebuilds_the_traded_price_from_later_splits():
    # A 3 for 2 split effective on 4 January applies to the two bars before it.
    bars = public_data.parse_chart(split_payload([("2024-01-04", 3.0, 2.0)]))
    assert bars["split_factor"].tolist() == [1.5, 1.5, 1.0, 1.0]
    assert bars["raw_close"].tolist() == pytest.approx([15.0, 15.0, 10.0, 10.0])
    # The first five columns are untouched: dividend-adjusted prices, source volume.
    assert bars["close"].tolist() == pytest.approx([9.0] * 4)
    assert bars["volume"].tolist() == [300.0] * 4


def test_parse_chart_multiplies_every_later_split():
    bars = public_data.parse_chart(split_payload([("2024-01-03", 4.0, 1.0),
                                                  ("2024-01-05", 10.0, 1.0)]))
    assert bars["split_factor"].tolist() == [40.0, 10.0, 10.0, 1.0]
    assert bars["raw_close"].tolist() == pytest.approx([400.0, 100.0, 100.0, 10.0])
    # A reverse split (1 for 8) lowers the traded price of the earlier bars.
    reverse = public_data.parse_chart(split_payload([("2024-01-05", 1.0, 8.0)]))
    assert reverse["raw_close"].tolist() == pytest.approx([1.25, 1.25, 1.25, 10.0])


def test_parse_chart_without_events_trades_at_the_source_close():
    payload = split_payload([])
    del payload["events"]
    bars = public_data.parse_chart(payload)
    assert bars["split_factor"].tolist() == [1.0] * 4
    assert bars["raw_close"].tolist() == [10.0] * 4


def split_history(sessions: int = 280) -> pd.DataFrame:
    """A stock rising from 6 to about 8.8 in adjusted terms, with a dip on the
    last session (RSI(2) under 10, still above its 50-day average).  It split
    10 for 1 later, so it actually traded at ten times those prices."""
    closes = [6.0 + 0.01 * i for i in range(sessions)]
    closes[-1] = closes[-2] - 0.15
    bars = frame(closes, volumes=np.full(sessions, 10_000_000.0))
    bars["raw_close"] = bars["close"] * 10.0
    bars["split_factor"] = 10.0
    return bars


def test_backtest_admits_a_stock_that_split_later_when_it_traded_above_the_floor():
    stock_dip = {**DIP, "name": "stock_dip", "groups": ["stock"]}
    cfg = config([stock_dip], stocks={"NVDA": "Information Technology"}, min_history=260)
    cfg = replace(cfg, universe=replace(cfg.universe, filters=replace(
        cfg.universe.filters, min_price=10.0)))
    bars = {"SPY": frame([100.0 + 0.1 * i for i in range(280)]), "NVDA": split_history()}
    day = bars["NVDA"].index[-1].date()
    # Adjusted close about 8.6, traded price about 86: the floor of 10 reads the latter.
    result = run_backtest(cfg, bars, start=day, end=day)
    assert [(d.symbol, d.action) for _, d in result.decisions] == [("NVDA", Action.ENTER_LONG)]
    plain = {"SPY": bars["SPY"], "NVDA": bars["NVDA"][["open", "high", "low", "close", "volume"]]}
    refused = run_backtest(cfg, plain, start=day, end=day)
    assert [d.reason for _, d in refused.decisions] == ["below_min_price"]


def test_load_daily_reads_the_cache_and_downloads_only_what_is_missing(tmp_path, monkeypatch):
    (tmp_path / "AAA.json").write_text(json.dumps(PAYLOAD), encoding="utf-8")
    calls: list[str] = []

    def fake_download(symbol: str) -> dict:
        calls.append(symbol)
        if symbol == "BAD":
            raise OSError("no route")
        return PAYLOAD

    monkeypatch.setattr(public_data, "_download", fake_download)
    monkeypatch.setattr(public_data.time, "sleep", lambda seconds: None)
    out = public_data.load_daily(["AAA", "BBB", "BAD"], tmp_path)
    assert calls == ["BBB", "BAD"]
    assert sorted(out) == ["AAA", "BBB"]
    pd.testing.assert_frame_equal(out["AAA"], out["BBB"])
    assert json.loads((tmp_path / "BBB.json").read_text(encoding="utf-8")) == PAYLOAD
    assert sorted(path.name for path in tmp_path.iterdir()) == ["AAA.json", "BBB.json"]

    calls.clear()
    public_data.load_daily(["AAA", "BBB"], tmp_path)
    assert calls == []                              # everything comes from the cache
    public_data.load_daily(["AAA"], tmp_path, refresh=True)
    assert calls == ["AAA"]


def test_public_data_says_it_is_not_for_live_use():
    assert "live runner never uses" in " ".join(public_data.__doc__.split())
