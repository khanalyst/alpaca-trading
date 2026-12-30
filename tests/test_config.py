"""Configuration loader: defaults, strictness and the stocks file."""

from __future__ import annotations

import copy
from dataclasses import fields
from pathlib import Path

import pytest
import yaml

from book.config import (Config, ConfigError, LLMConfig, SLEEVE_KINDS, from_mapping,
                         load_config, runtime_dir)
from book.models import Group, Side, SleeveStatus
from book.sleeves import build_sleeves
from book.universe import build_instruments

REPO = Path(__file__).resolve().parents[1]


def minimal(**overrides) -> dict:
    """A small valid configuration that needs no file on disk."""
    raw = {"universe": {"index_etfs": ["SPY", "QQQ"], "stocks_file": None}}
    raw.update(overrides)
    return raw


def write(tmp_path: Path, raw: dict, name: str = "config.yaml") -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# Defaults
# --------------------------------------------------------------------------

def test_repository_config_loads_and_builds_its_sleeves():
    config = load_config(REPO / "config.yaml")
    assert config.mode == "paper"
    assert config.universe.index_etfs == ("SPY", "QQQ", "IWM", "DIA")
    assert config.universe.sector_etfs["XLF"] == "Financials"
    assert config.universe.stocks["AAPL"] == "Information Technology"
    groups = config.universe.groups()
    assert groups["SPY"] == (Group.INDEX_ETF, "")
    assert groups["XLE"] == (Group.SECTOR_ETF, "Energy")
    assert groups["JPM"] == (Group.STOCK, "Financials")
    assert groups["TLT"] == (Group.SECTOR_ETF, "Treasuries long")
    assert [item.name for item in config.sleeves] == [
        "etf_dip_buy", "index_weak_close", "index_rally_fade", "stock_dip_buy",
        "multi_asset_trend_follow", "stock_rally_fade", "stock_xs_reversal"]
    fade = config.sleeves[2]
    assert (fade.side, fade.status, fade.size_multiplier, fade.priority) == (
        Side.SHORT, SleeveStatus.PROBATIONARY, 0.25, 30)
    assert fade.params["rsi_above"] == 90.0 and isinstance(fade.params["rsi_period"], float)
    assert config.evaluation.benchmark in groups
    assert all(item.kind in SLEEVE_KINDS for item in config.sleeves)
    # Single-stock shorts ship switched off: no tested price rule made money.
    built = build_sleeves(config)
    assert [sleeve.name for sleeve in built] == [
        "etf_dip_buy", "index_weak_close", "index_rally_fade", "stock_dip_buy",
        "multi_asset_trend_follow"]
    # Only the trend sleeve trades the extra ETFs (bonds, gold, commodities, international).
    instruments = build_instruments(config.universe)
    extras = set(config.universe.extra_etfs)
    assert len(extras) == 8
    traded = {sleeve.name: set(sleeve.symbols(instruments)) for sleeve in built}
    assert extras <= traded["multi_asset_trend_follow"] and len(
        traded["multi_asset_trend_follow"]) == 21
    assert all(not extras & symbols for name, symbols in traded.items()
               if name != "multi_asset_trend_follow")
    assert len(traded["etf_dip_buy"]) == 13
    assert {item.name for item in config.sleeves if not item.enabled} == {
        "stock_rally_fade", "stock_xs_reversal"}
    assert config.llm.enabled is False
    # The analyst's budget, prices and switches are written out, not hidden defaults.
    written = yaml.safe_load((REPO / "config.yaml").read_text(encoding="utf-8"))["llm"]
    assert set(written) == {item.name for item in fields(LLMConfig)}


def test_an_almost_empty_mapping_gets_the_documented_defaults():
    config = from_mapping(minimal())
    assert config == from_mapping(minimal())
    assert config.sleeves == () and config.universe.stocks == {}
    assert config.portfolio.sizes.index_etf == 0.10
    assert config.portfolio.caps.gross == 0.80 and config.portfolio.caps.max_positions == 40
    assert config.risk.require_easy_to_borrow is True
    assert config.execution.style == "moc"
    assert config.costs.stock == 3.0
    assert config.universe.filters.min_history_bars == 260
    assert config.paths.runtime_dir == "runtime"
    assert isinstance(config, Config)


def test_default_stocks_file_is_resolved_next_to_the_config_file(tmp_path):
    (tmp_path / "universe").mkdir()
    (tmp_path / "universe" / "stocks.csv").write_text(
        "# a comment line\nsymbol,sector\naapl,Information Technology\nJPM, Financials \n",
        encoding="utf-8")
    config = load_config(write(tmp_path, {}))
    assert config.universe.stocks == {"AAPL": "Information Technology", "JPM": "Financials"}
    assert config.universe.stocks_file == "universe/stocks.csv"


def test_load_config_reads_json_as_well_as_yaml(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"universe": {"index_etfs": ["SPY"], "stocks_file": null}}',
                    encoding="utf-8")
    assert load_config(path).universe.index_etfs == ("SPY",)


def test_fingerprint_is_stable_and_changes_with_the_trading_configuration():
    base = from_mapping(minimal())
    assert base.fingerprint() == from_mapping(minimal()).fingerprint()
    assert len(base.fingerprint()) == 16
    changed = from_mapping(minimal(costs={"stock": 5.0}))
    assert changed.fingerprint() != base.fingerprint()


# --------------------------------------------------------------------------
# Strictness
# --------------------------------------------------------------------------

SLEEVE = {"name": "dip", "kind": "dip_buy", "side": "long", "groups": ["index_etf"],
          "params": {"rsi_period": 2, "rsi_below": 10, "trend_sma": 200, "exit_sma": 5,
                     "max_hold_days": 10}}


def sleeve(**changes) -> dict:
    raw = copy.deepcopy(SLEEVE)
    raw.update(changes)
    return raw


@pytest.mark.parametrize("raw, fragment", [
    (minimal(surprise=1), "unknown key(s) surprise"),
    (minimal(portfolio={"sizez": {}}), "portfolio: unknown key(s) sizez"),
    (minimal(portfolio={"caps": {"net": 0.5}}), "portfolio.caps: unknown key(s) net"),
    (minimal(risk={"catastrophe_exit": {"bond": 0.1}}), "unknown key(s) bond"),
    (minimal(execution={"stile": "moc"}), "execution: unknown key(s) stile"),
    ({"universe": {"index_etfs": ["SPY"], "stocks_file": None, "bonds": []}},
     "universe: unknown key(s) bonds"),
    ({"universe": {"index_etfs": ["SPY"], "stocks_file": None,
                   "filters": {"min_volume": 1}}}, "unknown key(s) min_volume"),
    (minimal(sleeves=[sleeve(colour="red")]), "sleeves[0]: unknown key(s) colour"),
])
def test_unknown_keys_are_rejected(raw, fragment):
    with pytest.raises(ConfigError) as error:
        from_mapping(raw)
    assert fragment in str(error.value)


@pytest.mark.parametrize("mode", ["live", "LIVE", "paper ", ""])
def test_anything_but_paper_mode_is_rejected(mode):
    with pytest.raises(ConfigError) as error:
        from_mapping(minimal(mode=mode))
    assert "paper" in str(error.value)


@pytest.mark.parametrize("raw, fragment", [
    (minimal(portfolio={"min_order_notional": "200"}), "portfolio.min_order_notional"),
    (minimal(portfolio={"caps": {"max_positions": 4.5}}), "max_positions"),
    (minimal(portfolio={"caps": {"max_positions": True}}), "max_positions"),
    (minimal(risk={"require_easy_to_borrow": "yes"}), "require_easy_to_borrow"),
    (minimal(execution={"style": 3}), "execution.style"),
    (minimal(execution={"max_orders_per_run": "many"}), "max_orders_per_run"),
    (minimal(data={"history_bars": 300.5}), "history_bars"),
    (minimal(costs={"stock": [3.0]}), "costs.stock"),
    (minimal(evaluation={"horizons_months": 6}), "horizons_months"),
    (minimal(llm={"enabled": 1}), "llm.enabled"),
    (minimal(portfolio=[1, 2]), "portfolio must be a mapping"),
    (minimal(sleeves={"name": "x"}), "sleeves must be a list"),
    (minimal(sleeves=["dip_buy"]), "sleeves[0] must be a mapping"),
    ({"universe": ["SPY"]}, "universe must be a mapping"),
    ([1, 2, 3], "config must be a mapping"),
])
def test_type_errors_are_rejected(raw, fragment):
    with pytest.raises(ConfigError) as error:
        from_mapping(raw)
    assert fragment in str(error.value)


def test_whole_numbers_are_accepted_where_a_fraction_is_expected():
    config = from_mapping(minimal(costs={"stock": 3}, portfolio={"min_order_notional": 200}))
    assert config.costs.stock == 3.0 and isinstance(config.costs.stock, float)
    assert config.portfolio.min_order_notional == 200.0


@pytest.mark.parametrize("raw, fragment", [
    (minimal(portfolio={"sizes": {"index_etf": 0.5}}), "portfolio.sizes.index_etf"),
    (minimal(portfolio={"sizes": {"stock_short": 0}}), "portfolio.sizes.stock_short"),
    (minimal(portfolio={"caps": {"gross": 2.0}}), "portfolio.caps.gross"),
    (minimal(portfolio={"caps": {"long_gross": 0.2, "short_gross": 0.2, "gross": 0.8}}),
     "cannot exceed long_gross + short_gross"),
    (minimal(portfolio={"caps": {"max_positions": 0}}), "max_positions"),
    (minimal(risk={"daily_loss_stop_pct": 0.5}), "daily_loss_stop_pct"),
    (minimal(risk={"catastrophe_exit": {"stock_long": 0.9}}), "catastrophe_exit.stock_long"),
    (minimal(execution={"style": "vwap"}), "execution.style"),
    (minimal(execution={"decision_minutes_before_close": 5}), "precede the MOC cutoff"),
    (minimal(execution={"limit_minutes_before_close": 20}), "limit fallback"),
    (minimal(data={"feed": "otc"}), "data feeds"),
    (minimal(data={"history_bars": 100}), "history_bars"),
    (minimal(evaluation={"alpha_spend": [0.04, 0.04]}), "alpha"),
    (minimal(evaluation={"horizons_months": [6]}), "alpha"),
    (minimal(evaluation={"benchmark": "VTI"}), "benchmark"),
    (minimal(llm={"provider": "other"}), "llm.provider"),
])
def test_out_of_range_and_inconsistent_values_are_rejected(raw, fragment):
    with pytest.raises(ConfigError) as error:
        from_mapping(raw)
    assert fragment in str(error.value)


def test_catastrophe_exit_levels_for_etfs_are_optional():
    config = from_mapping(minimal(risk={"catastrophe_exit": {"index_etf": None,
                                                              "sector_etf": 0.2}}))
    assert config.risk.catastrophe_exit.index_etf is None
    assert config.risk.catastrophe_exit.sector_etf == 0.2
    assert config.risk.catastrophe_exit.stock_short == 0.15


def test_catastrophe_exit_for_stocks_may_be_switched_off_with_null():
    config = from_mapping(minimal(risk={"catastrophe_exit": {"stock_long": None}}))
    assert config.risk.catastrophe_exit.stock_long is None


def test_non_numeric_sleeve_values_are_rejected():
    # These currently surface as a plain ValueError; ConfigError is a ValueError,
    # so the assertion keeps holding if the loader starts wrapping them.
    for changes in ({"params": {"rsi_period": "two"}}, {"size_multiplier": "big"},
                    {"priority": "first"}):
        with pytest.raises(ValueError):
            from_mapping(minimal(sleeves=[sleeve(**changes)]))


@pytest.mark.parametrize("changes, fragment", [
    ({"kind": "momentum"}, "kind must be one of"),
    ({"side": "flat"}, "sleeves[0]"),
    ({"groups": ["bonds"]}, "sleeves[0]"),
    ({"groups": []}, "groups must not be empty"),
    ({"status": "live"}, "sleeves[0]"),
    ({"size_multiplier": 0}, "size_multiplier"),
    ({"size_multiplier": 1.5}, "size_multiplier"),
    ({"params": [1, 2]}, "sleeves[0].params must be a mapping"),
    ({"kind": "xs_reversal", "groups": ["index_etf"]}, "stock group only"),
])
def test_invalid_sleeves_are_rejected(changes, fragment):
    with pytest.raises(ConfigError) as error:
        from_mapping(minimal(sleeves=[sleeve(**changes)]))
    assert fragment in str(error.value)


@pytest.mark.parametrize("missing", ["name", "kind", "side", "groups"])
def test_sleeve_needs_its_required_keys(missing):
    raw = sleeve()
    del raw[missing]
    with pytest.raises(ConfigError) as error:
        from_mapping(minimal(sleeves=[raw]))
    assert f"missing {missing}" in str(error.value)


def test_sleeve_names_must_be_unique_and_disabled_sleeves_are_kept_but_not_enabled():
    with pytest.raises(ConfigError) as error:
        from_mapping(minimal(sleeves=[sleeve(), sleeve()]))
    assert "unique" in str(error.value)
    config = from_mapping(minimal(sleeves=[sleeve(), sleeve(name="off", status="disabled")]))
    assert [item.name for item in config.sleeves] == ["dip", "off"]
    assert [item.name for item in config.enabled_sleeves()] == ["dip"]


# --------------------------------------------------------------------------
# Stocks file and duplicate symbols
# --------------------------------------------------------------------------

def stocks_config(tmp_path: Path, csv_text: str | None, **universe) -> Path:
    if csv_text is not None:
        (tmp_path / "stocks.csv").write_text(csv_text, encoding="utf-8")
    return write(tmp_path, {"universe": {"index_etfs": ["SPY"], "stocks_file": "stocks.csv",
                                         **universe}})


def test_stocks_file_is_merged_with_inline_stocks_which_take_precedence(tmp_path):
    path = stocks_config(tmp_path, "symbol,sector\nAAPL,Tech\nXOM,Energy\n",
                         stocks={"AAPL": "Information Technology", "KO": "Consumer Staples"})
    config = load_config(path)
    assert config.universe.stocks == {"AAPL": "Information Technology", "XOM": "Energy",
                                      "KO": "Consumer Staples"}


def test_inline_stocks_alone_do_not_need_a_file(tmp_path):
    path = write(tmp_path, {"universe": {"index_etfs": ["SPY"],
                                         "stocks": {"brk.b": "Financials"}}})
    config = load_config(path)
    assert config.universe.stocks == {"BRK.B": "Financials"}
    assert config.universe.stocks_file is None


@pytest.mark.parametrize("csv_text, fragment", [
    (None, "stocks_file not found"),
    ("symbol,sector\nAAPL,Tech\nAAPL,Tech\n", "duplicate symbol AAPL"),
    ("symbol,sector\nAAPL,\n", "AAPL has no sector"),
    ("symbol,sector\nAA PL,Tech\n", "invalid symbol"),
    ("symbol,sector\nTOOLONGNAME,Tech\n", "invalid symbol"),
    ("ticker,sector\nAAPL,Tech\n", "invalid symbol"),
])
def test_bad_stocks_files_are_rejected(tmp_path, csv_text, fragment):
    with pytest.raises(ConfigError) as error:
        load_config(stocks_config(tmp_path, csv_text))
    assert fragment in str(error.value)


@pytest.mark.parametrize("universe", [
    {"index_etfs": ["SPY", "SPY"], "stocks_file": None},
    {"index_etfs": ["SPY"], "sector_etfs": {"spy": "Financials"}, "stocks_file": None},
    {"index_etfs": ["SPY"], "sector_etfs": {"XLF": "Financials"},
     "stocks": {"XLF": "Financials"}},
    {"index_etfs": ["SPY", "AAPL"], "stocks": {"AAPL": "Information Technology"}},
])
def test_symbol_in_more_than_one_place_is_rejected(universe):
    with pytest.raises(ConfigError) as error:
        from_mapping({"universe": universe})
    assert "more than one group" in str(error.value)


def test_stock_duplicated_between_file_and_etf_list_is_rejected(tmp_path):
    path = stocks_config(tmp_path, "symbol,sector\nSPY,Funds\n")
    with pytest.raises(ConfigError) as error:
        load_config(path)
    assert "SPY appears in more than one group" in str(error.value)


def test_missing_or_unparseable_config_file_is_a_config_error(tmp_path):
    with pytest.raises(ConfigError) as error:
        load_config(tmp_path / "absent.yaml")
    assert "not found" in str(error.value)
    broken = tmp_path / "broken.yaml"
    broken.write_text("mode: [paper\n", encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        load_config(broken)
    assert "cannot parse" in str(error.value)


@pytest.mark.parametrize("section, key, value", [
    ("universe.filters", "min_price", -5.0), ("universe.filters", "min_price", float("nan")),
    ("universe.filters", "min_history_bars", -1),
    ("universe.filters", "min_dollar_volume_20d", -1.0),
    ("portfolio", "min_order_notional", -100.0), ("costs", "stock", -50.0),
    ("data", "delayed_minutes", -30), ("data", "delayed_minutes", 5),
    ("data", "max_quote_age_seconds", -1), ("execution", "max_spread_bps", -1.0),
    ("execution", "limit_offset_bps", -20.0), ("execution", "max_orders_per_run", 0),
    ("execution", "reconcile_minutes_after_close", -5),
    ("schedule", "heartbeat_stale_seconds", 0), ("schedule", "monitor_interval_seconds", 0),
    ("evaluation", "horizons_months", [6, "twelve"]), ("evaluation", "alpha_spend", [-0.5, 0.04]),
    ("llm", "daily_cost_budget_usd", -1.0), ("llm", "daily_token_budget", 0),
])
def test_numeric_settings_out_of_range_are_refused(section, key, value):
    raw = minimal()
    node = raw
    for part in section.split("."):
        node = node.setdefault(part, {})
    node[key] = value
    with pytest.raises(ConfigError) as error:
        from_mapping(raw)
    assert key in str(error.value)


def test_a_disabled_sleeve_with_a_bad_parameter_is_refused_at_load():
    sleeve = {"name": "later", "kind": "dip_buy", "side": "long", "groups": ["index_etf"],
              "status": "disabled", "params": {"rsi_period": 2, "rsi_below": 10, "trend_sma": 200,
                                               "exit_sma": 5, "max_hold_days": 10, "bogus": 1}}
    with pytest.raises(ConfigError, match="unknown param"):
        from_mapping(minimal(sleeves=[sleeve]))


def test_the_runtime_directory_is_relative_to_the_config_file(tmp_path, monkeypatch):
    (tmp_path / "deploy").mkdir()
    path = write(tmp_path / "deploy", minimal(paths={"runtime_dir": "state"}))
    config = load_config(path)
    monkeypatch.chdir(tmp_path)
    assert runtime_dir(config, {}, path) == tmp_path / "deploy" / "state"
    assert runtime_dir(config, {"BOOK_RUNTIME_DIR": "/srv/book"}, path) == Path("/srv/book")


def test_extra_etfs_join_the_sector_group_and_need_an_opt_in_sleeve():
    raw = {"universe": {"index_etfs": ["SPY"], "sector_etfs": {"XLF": "Financials"},
                        "extra_etfs": {"TLT": "Treasuries"}, "stocks_file": None},
           "sleeves": [
               {"name": "dip", "kind": "dip_buy", "side": "long",
                "groups": ["index_etf", "sector_etf"],
                "params": {"rsi_period": 2, "rsi_below": 10, "trend_sma": 200, "exit_sma": 5,
                           "max_hold_days": 10}},
               {"name": "trend", "kind": "trend_follow", "side": "long",
                "groups": ["sector_etf"], "include_extra_etfs": True,
                "params": {"lookback_days": 63, "trend_sma": 200}}]}
    config = from_mapping(raw)
    assert config.universe.groups()["TLT"] == (Group.SECTOR_ETF, "Treasuries")
    instruments = build_instruments(config.universe)
    dip, trend = build_sleeves(config)
    assert dip.symbols(instruments) == ["SPY", "XLF"]
    assert trend.symbols(instruments) == ["TLT", "XLF"]

    clash = {**raw, "universe": {**raw["universe"], "extra_etfs": {"XLF": "Again"}}}
    with pytest.raises(ConfigError, match="more than one group"):
        from_mapping(clash)
    wrong_group = {**raw, "sleeves": [{**raw["sleeves"][1], "groups": ["index_etf"]}]}
    with pytest.raises(ConfigError, match="needs the sector_etf group"):
        from_mapping(wrong_group)
    not_bool = {**raw, "sleeves": [{**raw["sleeves"][1], "include_extra_etfs": "yes"}]}
    with pytest.raises(ConfigError, match="must be true or false"):
        from_mapping(not_bool)
