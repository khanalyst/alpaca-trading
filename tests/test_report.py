"""Reports and the cost model, on a journal populated by a simulator replay."""

from __future__ import annotations

import shutil
import statistics
from dataclasses import replace
from datetime import date, datetime

import pytest

from book import costs, report, runner
from book.alpaca import BrokerRejected
from book.models import UTC, AccountSnapshot, Exposure
from book.sim import SimBroker
from book.store import Store
from tests.test_execution import Env, make_config, random_bars, scenario_bars, scenario_days

SYMBOLS = ["SPY", "QQQ", "XLF", "AAPL", "JPM"]


@pytest.fixture(scope="module")
def replayed(tmp_path_factory):
    """(config, runtime directory, session dates) of a 120-session replay."""
    root = tmp_path_factory.mktemp("replay")
    bars = random_bars(SYMBOLS, sessions=420)
    config = make_config(root)
    sessions = [stamp.date() for stamp in bars["SPY"].index[300:]]
    result = runner.replay(config, bars, start=sessions[0], end=sessions[-1],
                           store_dir=root / "journal")
    assert result["statuses"] == {"run_close:completed": 120, "run_reconcile:completed": 120}
    return config, root / "journal", sessions


@pytest.fixture
def journal(replayed, tmp_path):
    """A private copy of the replay journal, so a test may write to it."""
    config, source, sessions = replayed
    shutil.copytree(source, tmp_path / "journal")
    with Store(tmp_path / "journal") as store:
        yield config, store, sessions


# --------------------------------------------------------------------------
# Costs
# --------------------------------------------------------------------------

def order_row(**values) -> dict:
    row = {"symbol": "SPY", "side": "buy", "qty": 10, "filled_qty": 10, "filled_avg_price": 100.1,
           "ref_price": 100.0, "official_close": 100.05, "bid": 99.99, "ask": 100.01}
    return {**row, **values}


def test_order_costs_are_side_aware_and_positive_when_worse():
    bought = costs.order_costs(order_row())
    assert bought["half_spread_bps"] == pytest.approx(1.0, rel=1e-3)
    assert bought["slippage_bps_vs_ref"] == pytest.approx(10.0)
    assert bought["slippage_bps_vs_close"] == pytest.approx(4.9975, rel=1e-4)
    sold = costs.order_costs(order_row(side="sell", filled_avg_price=99.9))
    assert sold["slippage_bps_vs_ref"] == pytest.approx(10.0)          # received less: worse
    better = costs.order_costs(order_row(side="sell", filled_avg_price=100.2))
    assert better["slippage_bps_vs_ref"] == pytest.approx(-20.0)
    unfilled = costs.order_costs(order_row(filled_qty=0, filled_avg_price=None, bid=None,
                                           official_close=None))
    assert unfilled == {"half_spread_bps": None, "slippage_bps_vs_ref": None,
                        "slippage_bps_vs_close": None}


def test_cost_model_prefers_symbol_then_group_then_the_assumption(tmp_path):
    env = Env.build(tmp_path, scenario_bars())
    a, b, _, _ = scenario_days(env.world.bars)
    env.world.set_drift_bps(-5.0)                        # decisions 5 bps under the close
    for day in (a, b):
        runner.run_close(env.go(day, 15, 44), **env.deps())
        runner.run_reconcile(env.go(day, 16, 20), **env.deps())
    assumed = {"index_etf": 2.0, "sector_etf": 2.0, "stock": 3.0}
    assert costs.cost_model(env.store, env.config) == {**assumed, "AAPL": 3.0, "QQQ": 2.0,
                                                       "SPY": 2.0, "XLF": 2.0}
    # With a low bar for "enough fills" the measurements take over.  Every fill was at the
    # official close, so the cost against it is zero while the slippage against the
    # reference shows the 5 bps drift (worse for buys, better for the short sale).
    measured = costs.cost_model(env.store, env.config, min_fills=1)
    assert measured == pytest.approx({"index_etf": 0.0, "sector_etf": 0.0, "stock": 0.0,
                                      "AAPL": 0.0, "QQQ": 0.0, "SPY": 0.0, "XLF": 0.0}, abs=1e-9)
    rows = {row["group"]: row for row in costs.compare_with_assumption(env.store, env.config,
                                                                      min_fills=2)}
    assert (rows["index_etf"]["fills"], rows["index_etf"]["measured"]) == (2, True)
    assert (rows["stock"]["fills"], rows["stock"]["measured"], rows["stock"]["assumed_bps"]) == (
        1, False, 3.0)
    by_symbol = {row["symbol"]: costs.order_costs(row) for row in env.store.orders()}
    assert by_symbol["SPY"]["slippage_bps_vs_ref"] == pytest.approx(5.0, rel=1e-3)
    assert by_symbol["QQQ"]["slippage_bps_vs_ref"] == pytest.approx(-5.0, rel=1e-3)
    text = report.costs(env.store, env.config, min_fills=2)["markdown"]
    assert "| index_etf | 2 |" in text and "| AAPL | 3.0 |" in text
    env.store.close()


# --------------------------------------------------------------------------
# Fidelity
# --------------------------------------------------------------------------

def test_fidelity_scorecard_on_a_clean_replay(journal):
    config, store, sessions = journal
    card = report.fidelity(store, config, sessions)
    window = sessions[-config.evaluation.fidelity_review_sessions:]
    assert (card["start"], card["end"]) == (window[0].isoformat(), window[-1].isoformat())
    assert (card["sessions_expected"], card["close_runs_completed"],
            card["reconciles_completed"]) == (20, 20, 20)
    in_window = [row for row in store.orders(since=window[0])]
    assert card["orders_sent"] == len(in_window) > 0
    tally = card["orders_by_type"]["market/cls"]
    assert tally == {"sent": len(in_window), "filled": len(in_window), "partly_filled": 0,
                     "unfilled": 0, "rejected": 0}
    assert card["reject_rate"] == 0.0 and card["unsettled_orders"] == []
    overall = card["slippage"]["all"]["slippage_bps_vs_close"]
    assert overall["n"] == len(in_window) and overall["median"] == pytest.approx(0.0, abs=1e-9)
    assert card["sessions_with_unreconciled_positions"] == [] and card["alerts"]["critical"] == 0
    assert card["criteria"] == {"review_window_complete": True,
                                "every_scheduled_run_completed": True,
                                "no_unreconciled_position_at_any_close": True,
                                "median_cost_within_2x_assumption": True,
                                "rejected_orders_below_2pct": True}
    assert card["passed"] is True
    text = report.render(card)
    assert text.count("- PASS:") == 5 and "Overall: PASS." in text
    assert "| market/cls |" in text and "## Slippage in basis points" in text


def test_fidelity_fails_on_missed_runs_breaks_rejections_and_costs(tmp_path):
    env = Env.build(tmp_path, scenario_bars())
    a, b, c, d = scenario_days(env.world.bars)
    env.world.set_drift_bps(0.0)

    def day(when: date, *, close: bool = True) -> None:
        if close:
            runner.run_close(env.go(when, 15, 44), **env.deps())
        runner.run_reconcile(env.go(when, 16, 20), **env.deps())

    day(a)
    env.go(b, 10, 0)
    env.world.reject_next("AAPL", "halted", at_close=True)
    day(b)
    day(c, close=False)                                  # a missed close run
    env.go(d, 10, 0)
    env.world.inject_position("JPM", 2)                  # a break at the close
    day(d)
    # Make the fills expensive: rewrite the official closes 10 bps away from the fills.
    env.store._db.execute("UPDATE orders SET official_close = filled_avg_price / 1.001 "
                          "WHERE side = 'buy' AND filled_qty > 0")
    card = report.fidelity(env.store, env.config, [a, b, c, d])
    assert card["missed_sessions"] == [c.isoformat()]
    assert card["sessions_with_unreconciled_positions"] == [d.isoformat()]
    assert card["orders_by_type"]["market/cls"]["rejected"] == 1
    assert card["reject_rate"] > 0.02
    assert card["criteria"] == {"review_window_complete": False,
                                "every_scheduled_run_completed": False,
                                "no_unreconciled_position_at_any_close": False,
                                "median_cost_within_2x_assumption": False,
                                "rejected_orders_below_2pct": False}
    assert card["passed"] is False and card["alerts"]["critical"] >= 1
    assert report.render(card).count("- FAIL:") == 4
    assert "- NOT YET: review window complete" in report.render(card)
    assert "Overall: NOT PASSED." in report.render(card)
    env.store.close()


def test_reports_on_an_empty_journal_say_so(tmp_path):
    config = make_config(tmp_path)
    with Store(tmp_path / "empty") as store:
        card = report.fidelity(store, config, [date(2026, 1, 5)])
        assert card["passed"] is False and "No close run" in card["markdown"]
        results = report.performance(store, config)
        assert results["trades"]["total"]["n"] == 0 and report.SAMPLE_WARNING in results["markdown"]
        verdict = report.evaluate(store, config, date(2026, 1, 5))
        assert verdict["start"] is None and "Not started" in verdict["markdown"]
        assert report.costs(store, config)["model"] == {"index_etf": 2.0, "sector_etf": 2.0,
                                                        "stock": 3.0}


# --------------------------------------------------------------------------
# Performance
# --------------------------------------------------------------------------

def test_performance_matches_the_journal(journal):
    config, store, sessions = journal
    results = report.performance(store, config)
    lots = store.closed_lots()
    total = results["trades"]["total"]
    pnl_bps = [lot.side.sign * (lot.exit_price / lot.entry_price - 1) * 1e4 for lot in lots]
    assert total["n"] == len(lots) > 20
    assert total["mean_pnl_bps"] == pytest.approx(statistics.fmean(pnl_bps))
    assert total["win_rate"] == pytest.approx(sum(value > 0 for value in pnl_bps) / len(lots))
    assert total["weeks"] == len({lot.entry_date.isocalendar()[:2] for lot in lots})
    by_sleeve = {name.removeprefix("sleeve "): row["n"] for name, row in results["trades"].items()
                 if name.startswith("sleeve ")}
    assert sum(by_sleeve.values()) == len(lots) and set(by_sleeve) <= {
        "etf_dip_buy", "index_weak_close", "index_rally_fade", "stock_dip_buy"}
    cuts = results["trades"]
    assert cuts["long"]["n"] + cuts["short"]["n"] == len(lots)
    assert cuts["ETF"]["n"] + cuts["stock"]["n"] == len(lots)
    assert cuts["stock"]["n"] == sum(lot.symbol in ("AAPL", "JPM") for lot in lots)
    excess = [lot.side.sign * ((lot.exit_price / lot.entry_price)
                               - (lot.benchmark_exit_price / lot.benchmark_entry_price)) * 1e4
              for lot in lots]
    assert total["mean_excess_bps"] == pytest.approx(statistics.fmean(excess))
    curve = results["equity_curve"]
    marks = [row["equity"] for row in store.equity_closes()]
    assert curve["sessions"] == 120
    assert curve["total_return"] == pytest.approx(marks[-1] / marks[0] - 1)
    assert curve["max_drawdown"] <= 0 and curve["annual_vol"] > 0
    fit = results["regression"]
    assert fit["n"] == 119 and -1 < fit["beta"] < 2
    text = results["markdown"]
    assert report.SAMPLE_WARNING in text and "Against SPY over 119 sessions: beta" in text
    assert "| sleeve etf_dip_buy |" in text and "| short |" in text


def test_alpha_and_beta_wait_for_sixty_sessions(tmp_path):
    env = Env.build(tmp_path, scenario_bars())
    for day in scenario_days(env.world.bars):
        runner.run_close(env.go(day, 15, 44), **env.deps())
        runner.run_reconcile(env.go(day, 16, 20), **env.deps())
    results = report.performance(env.store, env.config)
    assert results["regression"] is None and results["trades"]["total"]["n"] == 4
    assert "need at least 60 sessions" in results["markdown"]
    env.store.close()


# --------------------------------------------------------------------------
# Evaluate
# --------------------------------------------------------------------------

def test_evaluate_refuses_before_the_due_date_and_decides_once(journal):
    config, store, sessions = journal
    start = sessions[0]
    assert store.get_state(report.EVALUATION_START_KEY) == start.isoformat()
    six, twelve = report._add_months(start, 6), report._add_months(start, 12)

    early = report.evaluate(store, config, sessions[-1])
    assert [item["status"] for item in early["horizons"]] == ["not_due", "not_due"]
    assert f"Refusing to compute before {six}" in early["markdown"]
    assert "Pre-registered rule" in early["markdown"] and "6 months at 0.01" in early["markdown"]
    assert store.get_state(report.VERDICTS_KEY) is None

    # On the due date, before that session is reconciled, the data is not complete yet.
    pending = report.evaluate(store, config, six)
    assert [item["status"] for item in pending["horizons"]] == ["waiting", "not_due"]
    assert f"waiting for the reconcile of the first session on or after {six}" in (
        pending["markdown"])
    assert store.get_state(report.VERDICTS_KEY) is None
    _reconciled(store, six)

    first = report.evaluate(store, config, six)
    decided, waiting = first["horizons"]
    assert (decided["status"], waiting["status"]) == ("decided", "not_due")
    assert (decided["due"], decided["computed_on"], decided["alpha_spend"]) == (
        six.isoformat(), six.isoformat(), 0.01)
    assert decided["sessions"] == 119 and decided["trades"] == len(store.closed_lots())
    assert 0.0 <= decided["p_value"] <= 1.0 and 0.0 < decided["sign_flip_p"] <= 1.0
    assert decided["passed"] == (decided["p_value"] <= 0.01)
    assert store.get_state(report.VERDICTS_KEY) == {"6": {
        key: value for key, value in decided.items() if key != "status"}}

    # More data arrives; the stored verdict is printed again, never recomputed.
    later = date(six.year, six.month, six.day)
    store.record_equity(datetime(2030, 1, 2, 21, 20, tzinfo=UTC), sessions[-1], "close",
                        replace(_account(store), equity=1_000_000.0), Exposure())
    _reconciled(store, twelve)
    again = report.evaluate(store, config, later.replace(year=later.year + 2))
    assert again["horizons"][0] == decided
    assert again["horizons"][1]["status"] == "decided"
    assert again["horizons"][1]["due"] == twelve.isoformat()
    assert "NOT PASSED" in again["markdown"] or "PASS" in again["markdown"]
    assert set(store.get_state(report.VERDICTS_KEY)) == {"6", "12"}


def _reconciled(store: Store, day: date) -> None:
    """Journal a completed reconcile run for ``day`` (the journal ends earlier)."""
    run = store.start_run("reconcile", day, config_fingerprint="f", code_version="v")
    store.finish_run(run["run_id"], "completed", "{}")


def _account(store: Store):
    from book.models import AccountSnapshot
    row = store.equity_closes()[-1]
    return AccountSnapshot(row["equity"], row["cash"], row["buying_power"], row["last_equity"])


def test_month_arithmetic_handles_short_months_and_year_ends():
    assert report._add_months(date(2026, 8, 31), 6) == date(2027, 2, 28)
    assert report._add_months(date(2026, 12, 10), 6) == date(2027, 6, 10)
    assert report._add_months(date(2027, 2, 28), 12) == date(2028, 2, 28)


def test_a_verdict_without_enough_data_is_still_final(tmp_path):
    env = Env.build(tmp_path, scenario_bars())
    a, b, _, _ = scenario_days(env.world.bars)
    runner.run_close(env.go(a, 15, 44), **env.deps())
    runner.run_reconcile(env.go(a, 16, 20), **env.deps())
    _reconciled(env.store, report._add_months(a, 6))
    result = report.evaluate(env.store, env.config, report._add_months(a, 6))
    verdict = result["horizons"][0]
    assert (verdict["status"], verdict["passed"], verdict["p_value"], verdict["sessions"]) == (
        "decided", False, None, 0)
    assert verdict["inconclusive"] and "INCONCLUSIVE" in result["markdown"]
    env.store.close()


def test_a_horizon_with_a_handful_of_returns_is_inconclusive_not_a_pass(tmp_path):
    config = make_config(tmp_path)
    with Store(tmp_path / "rt") as store:
        store.set_state(report.EVALUATION_START_KEY, "2026-01-05")
        equity = {"2026-06-29": 100_000.0, "2026-06-30": 100_900.0, "2026-07-01": 101_600.0,
                  "2026-07-02": 102_500.0}
        for day, value in equity.items():
            store.record_equity(datetime(2026, 7, 3, tzinfo=UTC), date.fromisoformat(day), "close",
                                AccountSnapshot(value, value, value, value), Exposure(0.0, 0.0))
        store.set_state(report.BENCHMARK_CLOSES_KEY, {
            "2026-06-29": 600.0, "2026-06-30": 601.0, "2026-07-01": 600.5, "2026-07-02": 602.0})
        _reconciled(store, date(2026, 7, 6))
        verdict = report.evaluate(store, config, date(2026, 7, 10))["horizons"][0]
        assert (verdict["sessions"], verdict["inconclusive"], verdict["passed"],
                verdict["t_alpha"]) == (3, True, False, None)


# --------------------------------------------------------------------------
# Regressions from the review
# --------------------------------------------------------------------------

class NoCls(SimBroker):
    """An account that takes no market-on-close order."""

    def submit(self, request):
        if request.time_in_force == "cls":
            raise BrokerRejected("cls orders are not enabled for this account")
        return super().submit(request)


def test_fidelity_counts_a_refused_cls_order_as_a_fallback_not_a_rejection(tmp_path):
    env = Env.build(tmp_path, scenario_bars())
    env.broker = NoCls(env.world)
    days = scenario_days(env.world.bars)
    for day in days:
        runner.run_close(env.go(day, 15, 44), **env.deps())
        runner.run_reconcile(env.go(day, 16, 20), **env.deps())
    card = report.fidelity(env.store, env.config, days)
    assert card["moc_fallbacks"] == 3 and list(card["orders_by_type"]) == ["limit/day"]
    assert card["reject_rate"] == 0.0 and card["criteria"]["rejected_orders_below_2pct"]
    assert "replaced by a limit order: 3" in card["markdown"]
    env.store.close()


def test_returns_are_not_taken_across_a_session_without_a_close_mark(tmp_path):
    env = Env.build(tmp_path, scenario_bars())
    a, b, c, d = scenario_days(env.world.bars)
    for day in (a, b, c, d):
        runner.run_close(env.go(day, 15, 44), **env.deps())
        if day != b:
            runner.run_reconcile(env.go(day, 16, 20), **env.deps())
    runner.run_reconcile(env.go(d, 17, 0), session_date=b, **env.deps())    # catch-up: no mark
    assert [row["session_date"] for row in env.store.equity_closes()] == [
        a.isoformat(), c.isoformat(), d.isoformat()]
    assert list(report._returns(env.store).index) == [d.isoformat()]
    result = report.performance(env.store, env.config)
    assert result["equity_curve"]["sessions_without_mark"] == 1
    assert f"Sessions without a close mark: 1 ({b.isoformat()})" in result["markdown"]
    env.store.close()


def test_returns_before_the_evaluation_start_never_count(tmp_path):
    # Close marks recorded while no close run had completed (a killed book)
    # are not the book's results: neither the verdict nor performance uses them.
    config = make_config(tmp_path)
    with Store(tmp_path / "rt") as store:
        store.set_state(report.EVALUATION_START_KEY, "2026-07-01")
        equity = {"2026-06-29": 100_000.0, "2026-06-30": 100_000.0, "2026-07-01": 100_000.0,
                  "2026-07-02": 100_900.0, "2026-07-06": 101_600.0}
        for day, value in equity.items():
            store.record_equity(datetime(2026, 7, 7, tzinfo=UTC), date.fromisoformat(day),
                                "close", AccountSnapshot(value, value, value, value),
                                Exposure(0.0, 0.0))
        store.set_state(report.BENCHMARK_CLOSES_KEY, {
            "2026-06-29": 600.0, "2026-06-30": 601.0, "2026-07-01": 600.5, "2026-07-02": 602.0,
            "2026-07-06": 603.0})
        assert list(report._returns(store).index) == ["2026-07-02", "2026-07-06"]
        curve = report.performance(store, config)["equity_curve"]
        assert curve["sessions"] == 3


def test_fidelity_is_not_yet_due_before_the_review_window_is_full(journal):
    config, store, sessions = journal
    card = report.fidelity(store, config, sessions[:4])
    assert card["sessions_expected"] == 4 and card["passed"] is False
    assert card["criteria"]["review_window_complete"] is False
    assert all(value for name, value in card["criteria"].items()
               if name != "review_window_complete")
    assert "Overall: NOT YET DUE (4 of 20 sessions so far)." in card["markdown"]
