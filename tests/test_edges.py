"""Per-edge simulation and its results files (no network)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone

from book import cli, edges
from book.backtest import run_backtest
from book.models import SleeveStatus
from tests.test_execution import make_config, random_bars

SYMBOLS = ["SPY", "QQQ", "XLF", "AAPL", "JPM"]
NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def simulate(tmp_path):
    config = make_config(tmp_path)
    bars = random_bars(SYMBOLS)
    index = bars["SPY"].index
    start, end = index[230].date(), index[-1].date()
    return config, bars, start, end, edges.simulate(config, bars, start=start, end=end, now=NOW)


def test_every_sleeve_gets_a_record_with_its_own_settings_and_results(tmp_path):
    config, bars, start, end, records = simulate(tmp_path)
    names = [sleeve.name for sleeve in config.sleeves]
    assert list(records) == [*names, edges.BOOK_AS_CONFIGURED, edges.BOOK_ALL_EDGES]
    for sleeve in config.sleeves:
        record = records[sleeve.name]
        settings = record["configuration"]
        assert settings["kind"] == sleeve.kind and settings["side"] == sleeve.side.value
        assert settings["parameters"] == dict(sleeve.params)
        assert settings["status_in_config"] == sleeve.status.value
        assert record["generated_at"] == "2026-01-05T12:00:00Z"
        assert record["config_fingerprint"] == config.fingerprint()
        assert record["simulation"]["start"] == start.isoformat()
        # An edge's record holds that sleeve's trades only.
        assert set(record["results"]["by_sleeve"]) <= {sleeve.name}


def test_an_edge_runs_alone_and_matches_a_direct_backtest_of_that_sleeve(tmp_path):
    config, bars, start, end, records = simulate(tmp_path)
    name = "etf_dip_buy"
    alone = edges._only(config, {name})
    assert [sleeve.name for sleeve in alone.enabled_sleeves()] == [name]
    direct = run_backtest(alone, bars, start=start, end=end)
    assert records[name]["results"]["trades"]["n"] == len(direct.trades) > 0
    assert records[name]["results"]["equity"]["final_equity"] == float(direct.equity.iloc[-1])
    # The book as configured is the plain back-test of the configuration.
    book = run_backtest(config, bars, start=start, end=end)
    assert records[edges.BOOK_AS_CONFIGURED]["results"]["trades"]["n"] == len(book.trades)


def test_a_disabled_sleeve_is_simulated_and_keeps_its_status_label(tmp_path):
    base = make_config(tmp_path)
    off = base.sleeves[-1].name
    config = replace(base, sleeves=tuple(
        replace(sleeve, status=SleeveStatus.DISABLED) if sleeve.name == off else sleeve
        for sleeve in base.sleeves))
    bars = random_bars(SYMBOLS)
    index = bars["SPY"].index
    records = edges.simulate(config, bars, start=index[230].date(), end=index[-1].date(),
                             now=NOW)
    record = records[off]
    assert record["configuration"]["status_in_config"] == SleeveStatus.DISABLED.value
    assert record["results"]["trades"]["n"] > 0                  # it did run
    assert off not in records[edges.BOOK_AS_CONFIGURED]["configuration"]["sleeves"]
    assert off not in records[edges.BOOK_AS_CONFIGURED]["results"]["by_sleeve"]
    assert off in records[edges.BOOK_ALL_EDGES]["results"]["by_sleeve"]
    assert not config.sleeves[-1].enabled                        # the input is not changed


def test_write_stores_one_json_file_per_edge_and_a_summary(tmp_path):
    config, bars, start, end, records = simulate(tmp_path)
    paths = edges.write(records, tmp_path / "edges")
    assert sorted(path.name for path in paths) == sorted(
        [*(f"{name}.json" for name in records), edges.SUMMARY_FILE])
    for name in records:
        stored = json.loads((tmp_path / "edges" / f"{name}.json").read_text())
        assert stored["edge"] == name and {"configuration", "simulation", "results"} <= set(stored)
    summary = (tmp_path / "edges" / edges.SUMMARY_FILE).read_text()
    assert all(f"`{name}`" in summary for name in records)
    assert "NaN" not in "".join(path.read_text() for path in paths)


def test_the_command_line_writes_the_files(tmp_path, monkeypatch, capsys):
    config, bars, start, end, _ = simulate(tmp_path)
    monkeypatch.setattr(cli, "load_daily", lambda symbols, cache, refresh=False: bars)
    monkeypatch.setattr(cli, "load_config", lambda path: config)
    out = tmp_path / "out"
    code = cli.main(["--config", str(tmp_path / "config.yaml"), "edges", "--start", str(start),
                     "--end", str(end), "--out", str(out)], env={})
    assert code == 0
    assert (out / "etf_dip_buy.json").exists() and (out / edges.SUMMARY_FILE).exists()
    assert "# Edge results" in capsys.readouterr().out
