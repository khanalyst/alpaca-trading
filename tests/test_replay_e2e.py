"""End to end: the code that trades reproduces the backtest.

``runner.replay`` drives the live close and reconcile cycles through the
simulator, one session at a time, with the journal, the order ids, the
market-on-close orders and the settlement the paper account will see.
``backtest.run_backtest`` is the research loop.  Over the same bars and the
same configuration the two must produce the same closed trades (sleeve,
symbol, side, entry date, exit date, quantity).

Named exceptions, each one a setting of this comparison and not a tolerance:

1. ``cost_multiplier=0.0`` in the backtest.  The simulator fills
   market-on-close orders at the official close exactly; the backtest worsens
   every fill by the assumed cost.  With the cost left in, cash and therefore
   the share quantities of later entries drift apart.  The assumed cost is
   checked against real fills by the fidelity and cost reports instead.
2. The daily loss stop and the drawdown pause are widened so they never
   trigger.  The backtest has no risk overlay, so a session in which the live
   runner blocks entries has no counterpart there.  Both rules have their own
   tests in ``tests/test_runner.py``.

Nothing else differs: the replay does not run the monitor, so no catastrophe
exit is sent (the backtest has none either), and the simulator marks every
asset tradable, shortable and easy to borrow, as the backtest assumes.

The real-data check reads cached public daily bars from the folder named by
the environment variable ``BOOK_E2E_CACHE`` (files ``<SYMBOL>.json`` as
``book.public_data.load_daily`` writes them) and is skipped, with the reason,
when the variable is unset or the folder lacks the benchmark.  It never
downloads anything.  It uses every ETF of the repository ``config.yaml`` that
has data and, to keep the run near a minute, the first ``BOOK_E2E_STOCKS``
stocks (default 6); set that variable to a large number to replay the whole
universe.  The synthetic-data check always runs.
"""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest

from book import runner
from book.backtest import run_backtest
from book.config import Config, load_config
from book.public_data import parse_chart
from book.store import Store
from tests.test_execution import SLEEVES, make_config, random_bars

REPOSITORY = Path(__file__).resolve().parents[1]
CACHE_VARIABLE = "BOOK_E2E_CACHE"
TWO_YEARS = 505                                  # sessions


def without_risk_stops(config: Config) -> Config:
    """Named exception 2: stops so wide that they cannot trigger."""
    return replace(config, risk=replace(config.risk, daily_loss_stop_pct=0.2,
                                        drawdown_pause_pct=0.5))


def trade_keys(rows) -> list[tuple]:
    return sorted((str(row["sleeve"]), str(row["symbol"]), str(getattr(row["side"], "value",
                                                                       row["side"])),
                   str(row["entry_date"])[:10], str(row["exit_date"])[:10], int(row["qty"]))
                  for row in rows)


def assert_replay_matches_backtest(config: Config, bars: dict[str, pd.DataFrame],
                                   folder: Path) -> dict:
    sessions = bars[config.evaluation.benchmark].index[-TWO_YEARS:]
    start, end = sessions[0].date(), sessions[-1].date()
    replayed = runner.replay(config, bars, start=start, end=end, store_dir=folder)
    # Named exception 1: no cost haircut in the backtest.
    tested = run_backtest(config, bars, start=start, end=end, cost_multiplier=0.0)

    assert replayed["sessions"] == TWO_YEARS
    assert replayed["statuses"] == {"run_close:completed": TWO_YEARS,
                                    "run_reconcile:completed": TWO_YEARS}
    live = trade_keys(replayed["trades"])
    research = trade_keys(tested.trades.to_dict("records"))
    only_live = sorted(set(live) - set(research))
    only_research = sorted(set(research) - set(live))
    assert not only_live and not only_research, (
        f"{len(only_live)} trades only in the replay, {len(only_research)} only in the "
        f"backtest; first: {(only_live + only_research)[:5]}")
    assert live == research and len(live) > 100
    open_now = sorted((lot.sleeve, lot.symbol, lot.side.value, lot.entry_date, lot.qty)
                      for lot in replayed["open_lots"])
    assert open_now == sorted((lot.sleeve, lot.symbol, lot.side.value, lot.entry_date, lot.qty)
                              for lot in tested.open_lots)
    assert replayed["final_equity"] == pytest.approx(float(tested.equity.iloc[-1]), rel=1e-9)
    with Store(folder) as store:
        # A clean replay: nothing rejected, nothing unreconciled, no warning at all.
        assert store.events(min_level="warning") == []
        assert all(row["status"] == "filled" and row["settled_at"] for row in store.orders())
        assert len(store.equity_closes()) == TWO_YEARS
    return replayed


def test_replay_matches_the_backtest_on_synthetic_bars(tmp_path):
    symbols = ["SPY", "QQQ", "XLF", "AAPL", "JPM"]
    bars = random_bars(symbols, sessions=TWO_YEARS + 260)
    config = without_risk_stops(make_config(tmp_path))
    replayed = assert_replay_matches_backtest(config, bars, tmp_path / "journal")
    assert {row["sleeve"] for row in replayed["trades"]} >= {"etf_dip_buy", "index_weak_close"}
    assert {row["side"] for row in replayed["trades"]} == {"long", "short"}


def cached_bars(folder: Path, symbols) -> dict[str, pd.DataFrame]:
    """Bars of the symbols that have a cache file; nothing is downloaded."""
    import json
    return {symbol: parse_chart(json.loads((folder / f"{symbol}.json").read_text(encoding="utf-8")))
            for symbol in symbols if (folder / f"{symbol}.json").exists()}


def test_replay_matches_the_backtest_on_real_data_with_the_repository_config(tmp_path):
    config = load_config(REPOSITORY / "config.yaml")
    universe = config.universe
    benchmark = config.evaluation.benchmark
    folder = os.environ.get(CACHE_VARIABLE, "")
    if not folder:
        pytest.skip(f"{CACHE_VARIABLE} is not set; point it at a folder of cached "
                    "public daily bars to run the real-data check")
    cache = Path(folder)
    if not (cache / f"{benchmark}.json").is_file():
        pytest.skip(f"{CACHE_VARIABLE}={cache} has no {benchmark}.json for the benchmark")
    stock_limit = int(os.environ.get("BOOK_E2E_STOCKS", "6"))
    bars = cached_bars(cache, [*universe.index_etfs, *universe.sector_etfs,
                               *universe.extra_etfs])
    stocks = cached_bars(cache, sorted(universe.stocks))
    bars.update({symbol: stocks[symbol] for symbol in sorted(stocks)[:stock_limit]})
    if benchmark not in bars or len(bars[benchmark]) < TWO_YEARS + 300:
        pytest.skip("the cached data does not cover two years after the indicator history")
    # The repository configuration, restricted to the symbols that have data.
    config = without_risk_stops(replace(config, universe=replace(
        universe, index_etfs=tuple(name for name in universe.index_etfs if name in bars),
        sector_etfs={name: sector for name, sector in universe.sector_etfs.items() if name in bars},
        extra_etfs={name: label for name, label in universe.extra_etfs.items() if name in bars},
        stocks={name: sector for name, sector in universe.stocks.items() if name in bars},
        stocks_file=None), paths=replace(config.paths, runtime_dir=str(tmp_path / "runtime"))))
    assert len(config.universe.groups()) == len(bars) >= 10
    replayed = assert_replay_matches_backtest(config, bars, tmp_path / "journal")
    sleeves = {row["sleeve"] for row in replayed["trades"]}
    assert len(sleeves) >= 3
    if config.universe.extra_etfs:      # the trend sleeve went through the live cycles too
        assert "multi_asset_trend_follow" in sleeves
        extra = {row["symbol"] for row in replayed["trades"]} & set(config.universe.extra_etfs)
        assert extra and all(row["sleeve"] == "multi_asset_trend_follow"
                             for row in replayed["trades"] if row["symbol"] in extra)
    assert not (REPOSITORY / "runtime").exists()


def test_stock_shorts_and_the_weekly_reversal_go_through_the_live_cycles(tmp_path):
    # The switched-off single-stock rules, switched on: short stock entries
    # (stock_short sizing, the short caps) and the weekly cross-sectional
    # rebalance must run in the close and reconcile cycles as in the backtest.
    stocks = {"AAPL": "Information Technology", "MSFT": "Information Technology",
              "NVDA": "Information Technology", "ORCL": "Information Technology",
              "JPM": "Financials", "BAC": "Financials", "WFC": "Financials", "GS": "Financials"}
    bars = random_bars(["SPY", "QQQ", "XLF", *stocks], sessions=TWO_YEARS + 260, seed=5)
    sleeves = [*SLEEVES,
               {"name": "stock_rally_fade", "kind": "rally_fade", "side": "short",
                "groups": ["stock"], "size_multiplier": 0.25, "priority": 50,
                "params": {"rsi_period": 2, "rsi_above": 90, "trend_sma": 200, "exit_sma": 5,
                           "max_hold_days": 10}},
               {"name": "stock_xs_reversal", "kind": "xs_reversal", "side": "long",
                "groups": ["stock"], "size_multiplier": 0.25, "priority": 60,
                "params": {"lookback_days": 5, "names_per_side": 2, "sector_neutral": 1}}]
    config = without_risk_stops(make_config(tmp_path, sleeves=sleeves, universe={
        "index_etfs": ["SPY", "QQQ"], "sector_etfs": {"XLF": "Financials"}, "stocks": stocks,
        "filters": {"min_history_bars": 210}}))
    replayed = assert_replay_matches_backtest(config, bars, tmp_path / "journal")
    trades = replayed["trades"]
    fades = [row for row in trades if row["sleeve"] == "stock_rally_fade"]
    assert fades and {row["side"] for row in fades} == {"short"}
    weekly = [row for row in trades if row["sleeve"] == "stock_xs_reversal"]
    assert {row["side"] for row in weekly} == {"long", "short"}
    sessions = bars["SPY"].index

    def first_of_its_week(day) -> bool:
        stamp = pd.Timestamp(str(day)[:10])
        before = sessions[sessions.get_loc(stamp) - 1]
        return stamp.isocalendar()[:2] != before.isocalendar()[:2]
    assert all(first_of_its_week(row["entry_date"]) and first_of_its_week(row["exit_date"])
               for row in weekly)
