"""The research loop: grid files, in-sample selection, the budgeted holdout
test and the ledger (no network)."""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from book import cli, research
from book.stats import LordPlusPlus
from tests.test_execution import make_config, random_bars

SYMBOLS = ["SPY", "QQQ", "XLF", "AAPL", "JPM"]
NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
STOCKS = "symbol,sector\nAAPL,Information Technology\nJPM,Financials\n"


def setting(tmp_path: Path, sessions: int = 700):
    """A small configuration, random bars and two windows inside them."""
    (tmp_path / "universe").mkdir(exist_ok=True)
    (tmp_path / "universe" / "stocks_2016.csv").write_text(STOCKS)
    config = make_config(tmp_path)
    bars = random_bars(SYMBOLS, sessions=sessions)
    index = bars["SPY"].index
    windows = {"in_sample": [str(index[230].date()), str(index[460].date())],
               "holdout": [str(index[461].date()), str(index[-1].date())]}
    return config, bars, windows


def spec(windows: dict, **changes) -> dict:
    raw = {"id": "dip_grid", "title": "Dip buy thresholds", "rationale": "A test grid.",
           "kind": "dip_buy", "groups": ["index_etf", "sector_etf"],
           "fixed": {"rsi_period": 2, "trend_sma": 50, "max_hold_days": 5},
           "grid": {"rsi_below": [10, 30], "exit_sma": [5, 10]},
           "min_trades_in_sample": 3, **windows}
    raw.update(changes)
    return {key: value for key, value in raw.items() if value is not None}


# --------------------------------------------------------------------------
# Grid files
# --------------------------------------------------------------------------

def test_a_grid_expands_fixed_and_swept_parameters_into_variants(tmp_path):
    _, _, windows = setting(tmp_path)
    grid = research.grid_from_mapping(spec(windows))
    assert len(grid.variants) == 4
    assert grid.variants[0] == {"rsi_period": 2.0, "trend_sma": 50.0, "max_hold_days": 5.0,
                                "rsi_below": 10.0, "exit_sma": 5.0}
    assert grid.side.value == "long" and len(grid.sha256) == 64
    assert grid.window == (grid.in_sample[0], grid.holdout[1])


@pytest.mark.parametrize("change, fragment", [
    ({"surprise": 1}, "unknown key"),
    ({"kind": "martingale"}, "kind must be one of"),
    ({"grid": {"rsi_below": [10, 99]}}, "outside"),
    ({"grid": {"window": [3]}}, "has no parameter"),
    ({"grid": {"rsi_below": [10, 10]}}, "repeats a value"),
    ({"fixed": {"rsi_below": 10, "rsi_period": 2}}, "both fixed and in the grid"),
    ({"grid": {"rsi_below": list(range(5, 30)), "exit_sma": [5, 10]}}, "at most"),
    ({"in_sample": None}, "exactly one variant"),
    ({"holdout": ["2020-01-01", "2019-01-01"]}, "end must be after"),
    ({"id": "has space"}, "letters, digits and underscores"),
    ({"universe": {"index_etfs": ["SPY"]}}, "extra_etfs and stocks_file only"),
    ({"size_multiplier": 2}, "size_multiplier"),
    ({"origin": "rumour"}, "origin must be"),
])
def test_a_bad_grid_is_refused(tmp_path, change, fragment):
    _, _, windows = setting(tmp_path)
    with pytest.raises(research.ResearchError, match=fragment):
        research.grid_from_mapping(spec(windows, **change))


def test_overlapping_windows_are_refused(tmp_path):
    _, _, windows = setting(tmp_path)
    overlap = {"in_sample": windows["in_sample"],
               "holdout": [windows["in_sample"][1], windows["holdout"][1]]}
    with pytest.raises(research.ResearchError, match="overlap"):
        research.grid_from_mapping(spec(overlap))


def test_every_template_range_is_accepted_by_its_sleeve(tmp_path):
    """A grid inside the template ranges must build a sleeve for every kind."""
    config, _, windows = setting(tmp_path)
    middle = {
        "dip_buy": {"rsi_period": 2, "rsi_below": 10, "trend_sma": 200, "exit_sma": 5,
                    "max_hold_days": 10},
        "rally_fade": {"rsi_period": 2, "rsi_above": 90, "trend_sma": 200, "exit_sma": 5,
                       "max_hold_days": 10},
        "weak_close": {"ibs_below": 0.2, "max_hold_days": 1},
        "down_streak": {"down_days": 3, "trend_sma": 200, "exit_sma": 5, "max_hold_days": 10},
        "trend_follow": {"lookback_days": 126, "trend_sma": 200},
        "breakout": {"entry_days": 55, "exit_days": 20},
        "breakdown": {"entry_days": 55, "exit_days": 20},
        "turn_of_month": {"enter_days_before_end": 2, "exit_trading_day": 3},
        "xs_reversal": {"lookback_days": 5, "names_per_side": 2, "sector_neutral": 1},
        "xs_momentum": {"lookback_days": 126, "skip_days": 21, "names_per_side": 2,
                        "sector_neutral": 1},
    }
    assert set(middle) == set(research.TEMPLATES)
    for kind, params in middle.items():
        groups = ["stock"] if kind.startswith("xs_") else ["index_etf"]
        grid = research.grid_from_mapping(spec(
            {"holdout": windows["holdout"]}, id=f"one_{kind}", kind=kind, groups=groups,
            fixed=params, grid=None, in_sample=None))
        built = research.variant_config(config, grid, grid.variants[0], tmp_path)
        assert [sleeve.kind for sleeve in built.enabled_sleeves()] == [kind]


def test_the_research_universe_holds_the_grid_groups_and_the_benchmark(tmp_path):
    config, _, windows = setting(tmp_path)
    grid = research.grid_from_mapping(spec(
        windows, groups=["sector_etf"], universe={"extra_etfs": {"TLT": "Treasuries"}}))
    assert research.traded_symbols(config, grid, tmp_path) == ["TLT", "XLF"]
    assert research.symbols(config, grid, tmp_path) == ["SPY", "TLT", "XLF"]
    stocks = research.grid_from_mapping(spec(windows, groups=["stock"]))
    assert research.traded_symbols(config, stocks, tmp_path) == ["AAPL", "JPM"]
    missing = research.grid_from_mapping(spec(
        windows, groups=["stock"], universe={"stocks_file": "universe/none.csv"}))
    with pytest.raises(research.ResearchError, match="not found"):
        research.traded_symbols(config, missing, tmp_path)


# --------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------

def test_one_sided_p_values():
    assert research.p_one_sided(0.0) == pytest.approx(0.5)
    assert research.p_one_sided(1.6449) == pytest.approx(0.05, abs=1e-4)
    assert research.p_one_sided(-2.0) == pytest.approx(0.97725, abs=1e-4)
    assert research.p_one_sided(float("nan")) == 1.0 and research.p_one_sided(None) == 1.0


# --------------------------------------------------------------------------
# The sweep
# --------------------------------------------------------------------------

def test_the_choice_uses_in_sample_data_only(tmp_path):
    config, bars, windows = setting(tmp_path)
    grid = research.grid_from_mapping(spec(windows))
    ledger = research.Ledger(tmp_path / "a" / research.LEDGER_FILE)
    record = research.sweep(config, grid, bars, ledger, base=tmp_path, now=NOW)
    chosen = record["selection"]["selected"]
    assert chosen is not None
    best = max(range(4), key=lambda n: record["variants"][n]["in_sample"]["alpha_t"])
    assert chosen == best

    # Rewrite every price after the in-sample window: the choice must not move.
    cut = pd.Timestamp(grid.in_sample[1])
    other = random_bars(SYMBOLS, sessions=700, seed=77)
    rewritten = {symbol: pd.concat([df.loc[:cut], other[symbol].loc[cut:].iloc[1:] * 2.0])
                 for symbol, df in bars.items()}
    again = research.sweep(config, grid, rewritten,
                           research.Ledger(tmp_path / "b" / research.LEDGER_FILE),
                           base=tmp_path, now=NOW)
    assert again["selection"] == record["selection"]
    assert [row["in_sample"] for row in again["variants"]] == [
        row["in_sample"] for row in record["variants"]]
    assert again["test"]["alpha_t"] != record["test"]["alpha_t"]


def test_a_sweep_charges_exactly_one_test_and_a_second_run_is_refused(tmp_path):
    config, bars, windows = setting(tmp_path)
    grid = research.grid_from_mapping(spec(windows))
    ledger = research.Ledger(tmp_path / research.LEDGER_FILE)
    first_level = ledger.next_level()
    record = research.sweep(config, grid, bars, ledger, base=tmp_path, now=NOW)
    test = record["test"]
    (entry,) = ledger.entries()
    assert entry["id"] == "dip_grid" and entry["index"] == 1 and entry["variants"] == 4
    assert entry["level"] == first_level == test["level"]
    assert test["p_value"] == research.p_one_sided(test["alpha_t"])
    assert test["discovery"] == (test["p_value"] <= first_level)
    assert test["verdict"] in ("confirmed", "candidate", "rejected")
    assert test["cost_stress"]["cost_multiplier"] == research.COST_STRESS
    assert ledger.next_level() < first_level or test["discovery"]
    with pytest.raises(research.ResearchError, match="already in the ledger"):
        research.sweep(config, grid, bars, ledger, base=tmp_path, now=NOW)
    assert len(ledger.entries()) == 1


def test_a_look_reads_nothing_after_the_in_sample_window_and_records_nothing(tmp_path):
    config, bars, windows = setting(tmp_path)
    grid = research.grid_from_mapping(spec(windows))
    cut = pd.Timestamp(grid.in_sample[1])
    truncated = {symbol: df.loc[:cut] for symbol, df in bars.items()}
    look = research.sweep(config, grid, truncated, None, base=tmp_path, now=NOW)
    assert look["test"] is None
    assert all("holdout" not in row for row in look["variants"])
    full = research.sweep(config, grid, bars, None, base=tmp_path, now=NOW)
    assert full["variants"] == look["variants"] and full["selection"] == look["selection"]
    assert not (tmp_path / research.LEDGER_FILE).exists()


def test_a_fixed_grid_is_tested_as_it_stands(tmp_path):
    config, bars, windows = setting(tmp_path)
    grid = research.grid_from_mapping(spec(
        {"holdout": windows["in_sample"]}, id="fixed_dip", in_sample=None, grid=None,
        fixed={"rsi_period": 2, "trend_sma": 50, "max_hold_days": 5, "rsi_below": 30,
               "exit_sma": 5}))
    ledger = research.Ledger(tmp_path / research.LEDGER_FILE)
    record = research.sweep(config, grid, bars, ledger, base=tmp_path, now=NOW)
    assert record["selection"]["selected"] == 0
    assert "in_sample" not in record["variants"][0]
    assert record["test"]["alpha_t"] == record["variants"][0]["holdout"]["alpha_t"]
    with pytest.raises(research.ResearchError, match="nothing to\n? ?look at|nothing to"):
        research.sweep(config, grid, bars, None, base=tmp_path, now=NOW)


def test_a_grid_with_no_qualifying_variant_still_spends_its_test(tmp_path):
    config, bars, windows = setting(tmp_path)
    grid = research.grid_from_mapping(spec(windows, min_trades_in_sample=100_000))
    ledger = research.Ledger(tmp_path / research.LEDGER_FILE)
    record = research.sweep(config, grid, bars, ledger, base=tmp_path, now=NOW)
    assert record["selection"]["selected"] is None
    assert record["test"]["p_value"] == 1.0 and record["test"]["verdict"] == "rejected"
    assert ledger.entries()[0]["p_value"] == 1.0


def test_the_ledger_follows_the_lord_plus_plus_sequence(tmp_path):
    ledger = research.Ledger(tmp_path / research.LEDGER_FILE)
    reference = LordPlusPlus(research.ALPHA)
    for number, p_value in enumerate([0.4, 0.00001, 0.2, 0.03], start=1):
        expected_level = reference.next_level()
        expected = reference.record(p_value)
        index, level, discovery = ledger.charge({"id": f"g{number}", "p_value": p_value})
        assert (index, level, discovery) == (number, expected_level, expected)
    assert [entry["discovery"] for entry in ledger.entries()] == [False, True, False, False]
    assert ledger.next_level() == reference.next_level()
    with pytest.raises(research.ResearchError, match="already in the ledger"):
        ledger.charge({"id": "g2", "p_value": 0.5})


def verdict(discovery, holdout_t, in_sample_t=2.0, stressed_alpha=0.01, fixed=False,
            stressed_trade=5.0):
    grid = research.Grid(id="x", title="t", rationale="r", kind="dip_buy", groups=(),
                         variants=({},), holdout=(date(2020, 1, 1), date(2021, 1, 1)),
                         in_sample=None if fixed else (date(2018, 1, 1), date(2019, 1, 1)))
    chosen = {"holdout": {"alpha_t": holdout_t}, "in_sample": {"alpha_t": in_sample_t}}
    return research._verdict(grid, discovery, chosen, {
        "alpha_annual": stressed_alpha, "trades": {"mean_pnl_bps": stressed_trade}})


def test_verdicts():
    assert verdict(True, 3.5) == "confirmed"
    assert verdict(False, 1.5) == "candidate"
    assert verdict(False, 0.9) == "rejected"                       # weak on the holdout
    assert verdict(False, 1.5, in_sample_t=0.5) == "rejected"      # weak in-sample
    assert verdict(False, 1.5, stressed_alpha=-0.001) == "rejected"   # dies at 3x cost
    assert verdict(False, 1.5, stressed_trade=-2.0) == "rejected"     # loses per trade at 3x cost
    assert verdict(False, 1.5, in_sample_t=float("nan"), fixed=True) == "candidate"
    assert verdict(False, float("nan")) == "rejected"
    assert research._verdict(None, False, None, None) == "rejected"


# --------------------------------------------------------------------------
# Files and the command line
# --------------------------------------------------------------------------

def test_records_and_the_summary_are_written(tmp_path):
    config, bars, windows = setting(tmp_path)
    grid = research.grid_from_mapping(spec(windows))
    folder = tmp_path / "research"
    ledger = research.Ledger(folder / research.LEDGER_FILE)
    record = research.sweep(config, grid, bars, ledger, base=tmp_path, now=NOW)
    path = research.write_record(record, folder)
    stored = json.loads(path.read_text())
    assert stored["id"] == "dip_grid" and stored["spec"]["grid"] == {
        "rsi_below": [10, 30], "exit_sma": [5, 10]}
    assert "NaN" not in path.read_text()
    summary = research.write_summary(folder).read_text()
    assert "`dip_grid`" in summary and "Tests so far: 1." in summary
    assert f"**{record['test']['verdict']}**" in summary
    assert "`trend_follow`" in research.templates_markdown()


def test_the_command_line_checks_looks_and_sweeps(tmp_path, monkeypatch, capsys):
    config, bars, windows = setting(tmp_path)
    monkeypatch.setattr(cli, "load_daily", lambda symbols, cache: {
        symbol: bars[symbol] for symbol in symbols if symbol in bars})
    monkeypatch.setattr(cli, "load_config", lambda path: config)
    grid_file = tmp_path / "grid.json"
    grid_file.write_text(json.dumps(spec(windows)))
    folder = tmp_path / "out"
    base = ["--config", str(tmp_path / "config.yaml"), "research"]
    tail = [str(grid_file), "--dir", str(folder)]
    env = {"BOOK_RUNTIME_DIR": str(tmp_path / "rt")}

    assert cli.main([*base, "templates"], env=env) == 0
    assert "`xs_momentum`" in capsys.readouterr().out
    assert cli.main([*base, "check", *tail], env=env) == 0
    assert "dip_grid: dip_buy, 4 variant(s), 3 symbols, not tested yet" in capsys.readouterr().out
    assert cli.main([*base, "look", *tail], env=env) == 0
    assert "in-sample only, nothing recorded" in capsys.readouterr().out
    assert not folder.exists()

    assert cli.main([*base, "sweep", *tail], env=env) == 0
    assert "# Research results" in capsys.readouterr().out
    assert (folder / "results" / "dip_grid.json").exists()
    assert (folder / research.SUMMARY_FILE).exists()
    assert len(research.Ledger(folder / research.LEDGER_FILE).entries()) == 1

    assert cli.main([*base, "sweep", *tail], env=env) == 2          # a holdout is tested once
    assert "already in the ledger" in capsys.readouterr().err
    assert cli.main([*base, "check", *tail], env=env) == 0
    assert "already tested" in capsys.readouterr().out
    assert cli.main([*base, "summary", "--dir", str(folder)], env=env) == 0
    assert "`dip_grid`" in capsys.readouterr().out
    assert cli.main([*base, "sweep", "--dir", str(folder)], env=env) == 2   # no grid file
