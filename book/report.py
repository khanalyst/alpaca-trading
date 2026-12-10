"""Reports from the journal.  Plain arithmetic and Markdown; no model is
involved.

Each function returns a dictionary of figures with a rendered ``markdown``
entry.  ``fidelity`` judges the plumbing (did every run happen, did orders
fill near the assumed cost), ``performance`` describes the results,
``evaluate`` is the decide-once test of whether the book beat its benchmark,
and ``costs`` is the measured cost model.
"""

from __future__ import annotations

import calendar
import json
import math
import statistics
from datetime import date
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from . import costs as cost_model
from .config import Config
from .models import Group, to_jsonable
from .outbox import schedule_completeness, trade_row
from .stats import TRADING_DAYS, cluster_t, newey_west_alpha, sign_flip_pvalue
from .store import Store

EVALUATION_START_KEY = "evaluation_start"
VERDICTS_KEY = "evaluation_verdicts"
BENCHMARK_CLOSES_KEY = "benchmark_closes"
CALENDAR_SESSIONS_KEY = "calendar_sessions"     # broker sessions since the first close run
MIN_SESSIONS_FOR_ALPHA = 60
SAMPLE_WARNING = ("Sample-size warning: a few months of daily results cannot separate skill from "
                  "luck. Read these figures as a description of what happened, not as evidence "
                  "of an edge.")


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------

def _fmt(value: Any, digits: int = 1) -> str:
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:,.{digits}f}"
    return str(value)


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(_fmt(cell) for cell in row) + " |" for row in rows]
    return "\n".join(lines)


def _distribution(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0, "mean": None, "median": None, "p95": None}
    return {"n": len(values), "mean": statistics.fmean(values),
            "median": statistics.median(values), "p95": float(np.percentile(values, 95))}


# --------------------------------------------------------------------------
# Fidelity
# --------------------------------------------------------------------------

def fidelity(store: Store, config: Config,
             broker_calendar_sessions: Sequence[date]) -> dict[str, Any]:
    """The execution scorecard over the latest
    ``evaluation.fidelity_review_sessions`` sessions since the first close run.

    Pass criteria: the review window is full (that many sessions since the
    first close run); every scheduled close and reconcile run completed; no
    unreconciled position at any close; the median realised one-way cost of
    each group within twice its assumption; fewer than 2% of sent orders
    rejected.  A criterion without data is reported as such and does not
    pass.  Until the window is full the card is NOT YET DUE, unless another
    criterion has already failed.
    """
    runs = store.list_runs("close")
    first = date.fromisoformat(runs[0]["session_date"]) if runs else None
    window = [day for day in sorted(broker_calendar_sessions) if first and day >= first]
    review = config.evaluation.fidelity_review_sessions
    window = window[-review:]
    if not window:
        text = "# Execution fidelity\n\nNo close run has been journalled yet."
        return {"sessions_expected": 0, "criteria": {}, "passed": False, "markdown": text}
    start, end = window[0], window[-1]
    days = {day.isoformat() for day in window}
    schedule = schedule_completeness(store, window, end)
    reconciles = [row for row in store.list_runs("reconcile", since=start)
                  if row["session_date"] in days]
    reconciled = sum(1 for row in reconciles if row["status"] == "completed")
    breaks = []
    for row in reconciles:
        try:
            if json.loads(row["detail"] or "{}").get("mismatches"):
                breaks.append(row["session_date"])
        except ValueError:
            continue

    orders = [row for row in store.orders(since=start) if row["session_date"] in days]
    # A cls order refused and replaced by its -r1 limit order is a fallback,
    # counted on its own line, not a rejection.
    ids = {row["client_order_id"] for row in orders}
    fallbacks = [row for row in orders if row["time_in_force"] == "cls"
                 and f"{row['client_order_id']}-r1" in ids]
    sent = [row for row in orders if (row["broker_order_id"] or row["status"] == "rejected")
            and row not in fallbacks]
    by_type: dict[str, dict[str, int]] = {}
    for row in sent:
        tally = by_type.setdefault(f"{row['type']}/{row['time_in_force']}", {
            "sent": 0, "filled": 0, "partly_filled": 0, "unfilled": 0, "rejected": 0})
        tally["sent"] += 1
        if row["status"] == "rejected":
            tally["rejected"] += 1
        elif row["filled_qty"] >= row["qty"]:
            tally["filled"] += 1
        elif row["filled_qty"] > 0:
            tally["partly_filled"] += 1
        else:
            tally["unfilled"] += 1
    rejected = sum(tally["rejected"] for tally in by_type.values())
    reject_rate = rejected / len(sent) if sent else None

    groups = config.universe.groups()
    slippage: dict[str, dict[str, list[float]]] = {}
    for row in orders:
        measured = cost_model.order_costs(row)
        group = groups[row["symbol"]][0].value if row["symbol"] in groups else "other"
        for key in ("slippage_bps_vs_ref", "slippage_bps_vs_close"):
            if measured[key] is not None:
                slippage.setdefault(group, {}).setdefault(key, []).append(measured[key])
                slippage.setdefault("all", {}).setdefault(key, []).append(measured[key])
    slippage_stats = {group: {key: _distribution(values) for key, values in found.items()}
                      for group, found in sorted(slippage.items())}
    assumed = cost_model.assumed_costs(config)
    cost_rows = []
    for group, bps in assumed.items():
        found = slippage_stats.get(group, {}).get("slippage_bps_vs_close", _distribution([]))
        cost_rows.append({"group": group, "fills": found["n"], "median_bps": found["median"],
                          "assumed_bps": bps, "within_2x": None if found["median"] is None
                          else found["median"] <= 2 * bps})
    measured_groups = [row for row in cost_rows if row["within_2x"] is not None]
    events = [row for row in store.events()
              if start.isoformat() <= row["ts"][:10] <= end.isoformat()]
    alerts = {level: sum(1 for row in events if row["level"] == level)
              for level in ("info", "warning", "critical")}
    unsettled = [row["client_order_id"] for row in orders if not row["settled_at"]]

    criteria = {
        "review_window_complete": len(window) >= review,
        "every_scheduled_run_completed": (
            schedule["close_runs_completed"] == schedule["sessions_expected"] == reconciled),
        "no_unreconciled_position_at_any_close": not breaks,
        "median_cost_within_2x_assumption": (
            all(row["within_2x"] for row in measured_groups) if measured_groups else None),
        "rejected_orders_below_2pct": None if reject_rate is None else reject_rate < 0.02,
    }
    report = {
        "start": start.isoformat(), "end": end.isoformat(),
        "sessions_expected": schedule["sessions_expected"],
        "close_runs_completed": schedule["close_runs_completed"],
        "reconciles_completed": reconciled, "missed_sessions": schedule["missed_sessions"],
        "orders_by_type": by_type, "orders_sent": len(sent), "reject_rate": reject_rate,
        "moc_fallbacks": len(fallbacks),
        "slippage": slippage_stats, "cost_vs_assumption": cost_rows,
        "sessions_with_unreconciled_positions": breaks, "unsettled_orders": unsettled,
        "alerts": alerts, "criteria": criteria, "passed": all(criteria.values())}

    def verdict(value: bool | None) -> str:
        return "NO DATA" if value is None else "PASS" if value else "FAIL"

    others = [value for name, value in criteria.items() if name != "review_window_complete"]
    overall = ("PASS" if report["passed"] else "NOT PASSED" if False in others
               else f"NOT YET DUE ({len(window)} of {review} sessions so far)")

    parts = [
        f"# Execution fidelity, {start} to {end}",
        f"Sessions expected: {schedule['sessions_expected']}. Close runs completed: "
        f"{schedule['close_runs_completed']}. Reconciles completed: {reconciled}. "
        f"Missed sessions: {', '.join(schedule['missed_sessions']) or 'none'}.",
        "## Orders by type",
        _table(["type", "sent", "filled", "partly filled", "unfilled", "rejected"],
               [[kind, *tally.values()] for kind, tally in sorted(by_type.items())]),
        f"Market-on-close orders refused and replaced by a limit order: {len(fallbacks)}.",
        "## Slippage in basis points (positive is worse)",
        _table(["group", "against", "n", "mean", "median", "95th percentile"],
               [[group, key.removeprefix("slippage_bps_vs_"), *found.values()]
                for group, stats in slippage_stats.items() for key, found in stats.items()]),
        "## Realised cost against the assumption (one way, against the official close)",
        _table(["group", "fills", "median bps", "assumed bps", "within 2x"],
               [list(row.values()) for row in cost_rows]),
        f"Sessions with unreconciled positions at the close: {', '.join(breaks) or 'none'}. "
        f"Unsettled orders: {', '.join(unsettled) or 'none'}. Alerts: {alerts['critical']} "
        f"critical, {alerts['warning']} warning, {alerts['info']} info.",
        "## Criteria",
        "\n".join("- " + ("NOT YET" if name == "review_window_complete" and not value
                          else verdict(value)) + f": {name.replace('_', ' ')}"
                  for name, value in criteria.items()),
        f"Overall: {overall}."]
    return {**report, "markdown": "\n\n".join(parts)}


# --------------------------------------------------------------------------
# Performance
# --------------------------------------------------------------------------

def _trades(store: Store, config: Config, until: date | None = None) -> pd.DataFrame:
    """Closed lots as trade rows, with the instrument group and the ISO week
    of entry that the clustered statistics use."""
    sessions = [date.fromisoformat(row["session_date"]) for row in store.equity_closes()]
    groups = config.universe.groups()
    rows = []
    for lot in store.closed_lots():
        if until is not None and lot.exit_date > until:
            continue
        group = groups[lot.symbol][0] if lot.symbol in groups else None
        rows.append({**trade_row(lot, sessions), "week": lot.entry_date.isocalendar()[:2],
                     "kind": "stock" if group is Group.STOCK else "etf"})
    return pd.DataFrame(rows)


def _trade_stats(rows: pd.DataFrame) -> dict[str, Any]:
    if rows.empty:
        return {"n": 0, "win_rate": None, "mean_pnl_bps": None, "t_pnl": None,
                "mean_excess_bps": None, "t_excess": None, "weeks": 0}
    weeks = list(rows["week"])
    mean, t, clusters = cluster_t(rows["pnl_bps"], weeks)
    judged = rows.dropna(subset=["excess_bps"])
    excess, excess_t, _ = cluster_t(judged["excess_bps"].astype(float), list(judged["week"]))
    return {"n": len(rows), "win_rate": float((rows["pnl"] > 0).mean()), "mean_pnl_bps": mean,
            "t_pnl": t, "mean_excess_bps": excess, "t_excess": excess_t, "weeks": clusters}


def journal_sessions(store: Store, until: date | None = None) -> list[str]:
    """Sessions the journal knows of: those with a close run, a close mark or
    a benchmark close, and every broker-calendar session that a reconcile run
    recorded, so that a session the service missed entirely is known too."""
    known = ({row["session_date"] for row in store.list_runs("close")}
             | {row["session_date"] for row in store.equity_closes()}
             | set(store.get_state(BENCHMARK_CLOSES_KEY) or {})
             | set(store.get_state(CALENDAR_SESSIONS_KEY) or []))
    return sorted(day for day in known if until is None or day <= until.isoformat())


def _sessions_without_mark(store: Store, until: date | None = None) -> list[str]:
    """Known sessions between the first and the last close mark that have no
    close mark (a catch-up reconcile cannot record one)."""
    marked = {row["session_date"] for row in store.equity_closes()}
    known = [day for day in journal_sessions(store, until) if marked and day >= min(marked)]
    last = max((day for day in marked if day in known), default="")
    return [day for day in known if day not in marked and day < last]


def _returns(store: Store, until: date | None = None) -> pd.DataFrame:
    """Close-to-close returns of the book and of the benchmark between
    consecutive sessions that both have an equity mark.  A return across a
    session without a mark is left out rather than counted as one day.  Only
    returns after the evaluation start count: the start session's own return
    precedes the first decision, and earlier marks (a killed or failing book)
    are not the book's results."""
    equity = pd.Series({row["session_date"]: row["equity"] for row in store.equity_closes()},
                       dtype=float)
    benchmark = pd.Series(store.get_state(BENCHMARK_CLOSES_KEY) or {}, dtype=float)
    frame = pd.concat([equity.rename("book"), benchmark.rename("benchmark")], axis=1).sort_index()
    if until is not None:
        frame = frame[frame.index <= until.isoformat()]
    frame = frame.dropna(subset=["book"])
    position = {day: number for number, day in enumerate(journal_sessions(store, until))}
    days = list(frame.index)
    consecutive = [False][:len(days)] + [position[after] - position[before] == 1
                                         for before, after in zip(days, days[1:])]
    returns = pd.DataFrame({"book": frame["book"].pct_change(),
                            "benchmark": frame["benchmark"].pct_change()})[consecutive]
    start = store.get_state(EVALUATION_START_KEY)
    return returns[returns.index > start] if start else returns.iloc[:0]


def _regression(returns: pd.DataFrame) -> dict[str, Any] | None:
    paired = returns.dropna()
    if len(paired) < MIN_SESSIONS_FOR_ALPHA:
        return None
    return {**newey_west_alpha(paired["book"], paired["benchmark"], lag=5), "n": len(paired)}


def performance(store: Store, config: Config) -> dict[str, Any]:
    """Results per sleeve and in total, with the splits and the equity curve."""
    trades = _trades(store, config)
    cuts: dict[str, pd.DataFrame] = {"total": trades}
    if not trades.empty:
        cuts.update({f"sleeve {name}": rows for name, rows in trades.groupby("sleeve", sort=True)})
        cuts.update({label: trades[trades[column] == value] for label, column, value in (
            ("long", "side", "long"), ("short", "side", "short"), ("ETF", "kind", "etf"),
            ("stock", "kind", "stock"))})
    stats = {label: _trade_stats(rows) for label, rows in cuts.items()}
    start = store.get_state(EVALUATION_START_KEY) or "9999"
    marks = [row["equity"] for row in store.equity_closes() if row["session_date"] >= start]
    returns = _returns(store)
    curve: dict[str, Any] = {"sessions": len(marks)}
    if len(marks) > 1:
        series = pd.Series(marks, dtype=float)
        daily = returns["book"].dropna()
        deviation = float(daily.std(ddof=1)) if len(daily) > 1 else float("nan")
        curve.update(
            total_return=marks[-1] / marks[0] - 1.0,
            annual_vol=deviation * math.sqrt(TRADING_DAYS),
            sharpe=(float(daily.mean()) / deviation * math.sqrt(TRADING_DAYS)
                    if deviation > 0 else None),
            max_drawdown=float((series / series.cummax() - 1.0).min()))
    regression = _regression(returns)
    benchmark = config.evaluation.benchmark
    gaps = _sessions_without_mark(store)
    curve["sessions_without_mark"] = len(gaps)

    def percent(key: str) -> float | None:
        return None if curve.get(key) is None else float(curve[key]) * 100.0

    parts = [
        "# Performance", SAMPLE_WARNING,
        "## Closed trades (t-statistics clustered by ISO week of entry)",
        _table(["cut", "trades", "win rate", "mean pnl bps", "t", f"mean excess bps vs {benchmark}",
                "t", "weeks"],
               [[label, row["n"], row["win_rate"], row["mean_pnl_bps"], row["t_pnl"],
                 row["mean_excess_bps"], row["t_excess"], row["weeks"]]
                for label, row in stats.items()]),
        "## Equity curve (daily closes)",
        _table(["sessions", "total return %", "annual vol %", "Sharpe", "max drawdown %"],
               [[curve["sessions"], percent("total_return"), percent("annual_vol"),
                 curve.get("sharpe"), percent("max_drawdown")]]),
        f"Sessions without a close mark: {len(gaps)}"
        + (f" ({', '.join(gaps)}); daily returns across them are left out." if gaps else ".")]
    if regression is None:
        parts.append(f"Beta and alpha against {benchmark} need at least {MIN_SESSIONS_FOR_ALPHA} "
                     f"sessions with a benchmark close; {len(returns.dropna())} so far.")
    else:
        parts.append(f"Against {benchmark} over {regression['n']} sessions: beta "
                     f"{regression['beta']:.2f}, alpha {regression['alpha_annual'] * 100:.2f}% a "
                     f"year (Newey-West t {regression['t_alpha']:.2f}).")
    return {"trades": stats, "equity_curve": curve, "regression": regression,
            "warning": SAMPLE_WARNING, "markdown": "\n\n".join(parts)}


# --------------------------------------------------------------------------
# The decide-once evaluation
# --------------------------------------------------------------------------

def _add_months(day: date, months: int) -> date:
    index = day.month - 1 + months
    year, month = day.year + index // 12, index % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _verdict(store: Store, config: Config, months: int, spend: float, due: date,
             today: date) -> dict[str, Any]:
    """Compute one horizon's verdict on the data up to its due date."""
    verdict: dict[str, Any] = {"horizon_months": months, "due": due.isoformat(),
                               "computed_on": today.isoformat(), "alpha_spend": spend}
    paired = _returns(store, until=due).dropna()
    verdict["sessions_without_mark"] = len(_sessions_without_mark(store, until=due))
    # The same floor as the performance regression: a lag-5 Newey-West t on a
    # handful of returns can be anything, so too few is inconclusive, not a test.
    verdict["inconclusive"] = len(paired) < MIN_SESSIONS_FOR_ALPHA
    if not verdict["inconclusive"]:
        fit = newey_west_alpha(paired["book"], paired["benchmark"], lag=5)
        t = fit["t_alpha"]
        p_value = 0.5 * math.erfc(t / math.sqrt(2.0)) if math.isfinite(t) else None
        verdict.update(sessions=len(paired), alpha_annual=fit["alpha_annual"], beta=fit["beta"],
                       t_alpha=t, p_value=p_value,
                       passed=p_value is not None and p_value <= spend)
    else:
        verdict.update(sessions=len(paired), alpha_annual=None, beta=None, t_alpha=None,
                       p_value=None, passed=False)
    trades = _trades(store, config, until=due)
    judged = trades.dropna(subset=["excess_bps"]) if not trades.empty else trades
    if len(judged):
        mean, t, weeks = cluster_t(judged["excess_bps"].astype(float), list(judged["week"]))
        sums = judged.groupby("week")["excess_bps"].sum()
        verdict.update(trades=len(judged), excess_mean_bps=mean, excess_cluster_t=t,
                       excess_weeks=weeks, sign_flip_p=sign_flip_pvalue(list(sums)))
    else:
        verdict.update(trades=0, excess_mean_bps=None, excess_cluster_t=None, excess_weeks=0,
                       sign_flip_p=None)
    return to_jsonable(verdict)                  # NaN becomes null: the verdict is stored as JSON


def _reconciled_through(store: Store, due: date) -> bool:
    """True once a session on or after ``due`` has a completed reconcile, so
    that every equity and benchmark close up to ``due`` is in the journal."""
    return any(row["status"] == "completed" for row in store.list_runs("reconcile", since=due))


def evaluate(store: Store, config: Config, today: date) -> dict[str, Any]:
    """The pre-registered test of the book against its benchmark.

    The clock starts at the first completed close run.  Each horizon is
    computed once, on or after its due date and once a session on or after
    that date is reconciled, on the data up to the due date; the verdict is
    stored in the journal and later calls print it unchanged.
    """
    ev = config.evaluation
    rule = ("Pre-registered rule: at each horizon the book passes only if annualised alpha "
            f"against {ev.benchmark} is positive with a one-sided p-value (Newey-West t, lag 5, "
            "normal approximation) at or below that horizon's share of the 5% error budget: "
            + ", ".join(f"{months} months at {spend:g}"
                        for months, spend in zip(ev.horizons_months, ev.alpha_spend))
            + f". A horizon with fewer than {MIN_SESSIONS_FOR_ALPHA} paired daily returns is "
            "INCONCLUSIVE and does not pass. Each horizon is computed once and never "
            "recomputed. The per-trade excess "
            "return (cluster t by ISO week of entry, sign-flip p-value) is reported alongside "
            "and does not decide anything.")
    started = store.get_state(EVALUATION_START_KEY)
    if not started:
        text = f"# Evaluation\n\n{rule}\n\nNot started: no close run has completed yet."
        return {"start": None, "rule": rule, "horizons": [], "markdown": text}
    start = date.fromisoformat(started)
    stored = store.get_state(VERDICTS_KEY) or {}
    horizons, lines = [], []
    for months, spend in zip(ev.horizons_months, ev.alpha_spend):
        due = _add_months(start, months)
        if today < due:
            horizons.append({"horizon_months": months, "due": due.isoformat(),
                             "status": "not_due"})
            lines.append(f"- {months} months: not due. Refusing to compute before {due}.")
            continue
        if str(months) not in stored and not _reconciled_through(store, due):
            horizons.append({"horizon_months": months, "due": due.isoformat(),
                             "status": "waiting"})
            lines.append(f"- {months} months: due {due}, waiting for the reconcile of the first "
                         f"session on or after {due}, so that the data up to {due} is complete.")
            continue
        if str(months) not in stored:
            stored[str(months)] = _verdict(store, config, months, spend, due, today)
            store.set_state(VERDICTS_KEY, stored)
        verdict = stored[str(months)]
        horizons.append({**verdict, "status": "decided"})
        outcome = ("PASS" if verdict["passed"] else
                   f"INCONCLUSIVE (fewer than {MIN_SESSIONS_FOR_ALPHA} paired sessions)"
                   if verdict.get("inconclusive") else "NOT PASSED")
        lines.append(
            f"- {months} months (due {verdict['due']}, computed {verdict['computed_on']}): "
            f"{outcome}. Alpha "
            f"{_fmt(None if verdict['alpha_annual'] is None else verdict['alpha_annual'] * 100, 2)}"
            f"% a year, t {_fmt(verdict['t_alpha'], 2)}, one-sided p {_fmt(verdict['p_value'], 4)} "
            f"against {verdict['alpha_spend']:g}, beta {_fmt(verdict['beta'], 2)}, "
            f"{verdict['sessions']} sessions ({verdict.get('sessions_without_mark', 0)} without "
            f"a close mark). Secondary: {verdict['trades']} trades, mean excess "
            f"{_fmt(verdict['excess_mean_bps'])} bps, cluster t "
            f"{_fmt(verdict['excess_cluster_t'], 2)}, sign-flip p "
            f"{_fmt(verdict['sign_flip_p'], 4)}.")
    text = "\n\n".join(["# Evaluation", rule, f"Evaluation start: {start}.", "\n".join(lines),
                        SAMPLE_WARNING])
    return {"start": started, "rule": rule, "horizons": horizons, "markdown": text}


# --------------------------------------------------------------------------
# Costs
# --------------------------------------------------------------------------

def costs(store: Store, config: Config, *, min_fills: int = 20) -> dict[str, Any]:
    """The measured cost model next to the configured assumption."""
    rows = cost_model.compare_with_assumption(store, config, min_fills=min_fills)
    model = cost_model.cost_model(store, config, min_fills=min_fills)
    symbols = {key: value for key, value in model.items()
               if key not in cost_model.assumed_costs(config)}
    parts = [
        "# Execution cost model (one way, basis points, against the official close)",
        _table(["group", "fills", "median", "mean", "assumed", "median / assumed",
                f"measured (at least {min_fills} fills)"],
               [list(row.values()) for row in rows]),
        "## Cost per group and symbol used by `backtest --measured-costs`",
        _table(["key", "bps"], [[key, float(value)] for key, value in model.items()]),
        "A group or symbol with too few fills keeps the configured assumption (or its group's "
        "measured median). A plain `backtest` uses the assumptions in config.yaml."]
    return {"groups": rows, "model": model, "symbols": symbols, "markdown": "\n\n".join(parts)}


def render(report: Mapping[str, Any]) -> str:
    """The Markdown text of any report from this module."""
    return str(report["markdown"])
