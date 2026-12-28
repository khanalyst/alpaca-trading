"""One results file per edge.

An edge is one configured sleeve: a rule, its parameters, the instrument
groups it trades and its size.  ``simulate`` back-tests every sleeve in the
configuration on its own, the disabled ones included, so that each result
describes that rule alone and not what was left over after other sleeves
took the capital.  It also runs the book as configured and the book with
every sleeve switched on.

``write`` stores each record as ``<folder>/<edge>.json`` next to the exact
configuration and simulation settings that produced it, plus a generated
``SUMMARY.md``.  Performance figures live there and nowhere else: they go
stale with every new session, parameter change and code change, and a record
says which data, code and configuration it belongs to.

Research only.  The live runner never reads these files.
"""

from __future__ import annotations

import json
import math
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

from .backtest import BacktestResult, run_backtest, summarise
from .config import Config, SleeveConfig
from .models import Group, SleeveStatus, to_jsonable
from .stats import cluster_t
from .version import code_version

BOOK_AS_CONFIGURED = "_book_as_configured"
BOOK_ALL_EDGES = "_book_all_edges"
SUMMARY_FILE = "SUMMARY.md"
DATA_SOURCE = ("Yahoo Finance daily bars, adjusted for splits and dividends; the price and "
               "dollar-volume filters use reconstructed traded prices")


def _only(config: Config, names: set[str] | None) -> Config:
    """The configuration with exactly ``names`` trading (None: every sleeve).
    A disabled sleeve that is asked for runs as probationary, at its own size."""
    sleeves = []
    for sleeve in config.sleeves:
        wanted = names is None or sleeve.name in names
        if wanted and not sleeve.enabled:
            sleeve = replace(sleeve, status=SleeveStatus.PROBATIONARY)
        elif not wanted:
            sleeve = replace(sleeve, status=SleeveStatus.DISABLED)
        sleeves.append(sleeve)
    return replace(config, sleeves=tuple(sleeves))


def _cut(rows: pd.DataFrame) -> dict[str, Any]:
    """Trade statistics of one group of closed lots.  t-statistics cluster by
    the ISO week of entry, because trades opened in one week share one market move."""
    if len(rows) == 0:
        return {"n": 0}
    weeks = [tuple(day.isocalendar())[:2] for day in rows["entry_date"]]
    mean, t, clusters = cluster_t(rows["pnl_bps"], weeks)
    excess, excess_t, _ = cluster_t(rows["excess_bps"], weeks)
    return {
        "n": len(rows), "win_rate": float((rows["pnl"] > 0).mean()),
        "mean_pnl_bps": mean, "t": t, "mean_excess_bps": excess, "excess_t": excess_t,
        "weeks": clusters, "median_pnl_bps": float(rows["pnl_bps"].median()),
        "best_pnl_bps": float(rows["pnl_bps"].max()),
        "worst_pnl_bps": float(rows["pnl_bps"].min()),
        "mean_holding_days": float(rows["holding_days"].mean()),
        "total_pnl": float(rows["pnl"].sum()),
    }


def _results(result: BacktestResult, benchmark_close: pd.Series) -> dict[str, Any]:
    summary = summarise(result, benchmark_close)
    trades = result.trades
    equity = result.equity
    returns = equity / equity.shift(1).fillna(result.initial_equity) - 1.0
    yearly = ((1.0 + returns).groupby(returns.index.year).prod() - 1.0
              if len(returns) else pd.Series(dtype=float))
    entry_year = (pd.Series([day.year for day in trades["entry_date"]], index=trades.index)
                  if len(trades) else pd.Series(dtype=int))
    by_year = []
    for year in sorted({*yearly.index, *entry_year.unique()}):
        rows = trades[entry_year == year] if len(trades) else trades
        by_year.append({"year": int(year),
                        "equity_return": float(yearly.get(year, float("nan"))),
                        **{key: value for key, value in _cut(rows).items()
                           if key in ("n", "win_rate", "mean_pnl_bps", "mean_excess_bps")}})
    return {
        "equity": {key: summary.get(key) for key in (
            "sessions", "final_equity", "cagr", "annual_vol", "sharpe", "max_drawdown",
            "worst_year", "worst_year_return", "beta", "alpha_annual", "alpha_t",
            "trades_per_year", "avg_long_exposure", "avg_short_exposure",
            "avg_gross_exposure")},
        "trades": _cut(trades),
        "by_sleeve": {str(name): _cut(rows) for name, rows in trades.groupby("sleeve")},
        "by_side": {str(getattr(name, "value", name)): _cut(rows)
                    for name, rows in trades.groupby("side")},
        "by_group": {str(getattr(name, "value", name)): _cut(rows)
                     for name, rows in trades.groupby("group")},
        "exit_reasons": {str(name): int(count)
                         for name, count in trades["exit_reason"].value_counts().items()},
        "by_year": by_year,
        "open_lots_at_end": len(result.open_lots),
    }


def _sleeve_settings(config: Config, sleeve: SleeveConfig) -> dict[str, Any]:
    sizes = config.portfolio.sizes
    base = {Group.INDEX_ETF: sizes.index_etf, Group.SECTOR_ETF: sizes.sector_etf,
            Group.STOCK: (sizes.stock_long, sizes.stock_short)}
    position = {}
    for group in sleeve.groups:
        size = base[group]
        if isinstance(size, tuple):
            position[group.value] = {"long": size[0] * sleeve.size_multiplier,
                                     "short": size[1] * sleeve.size_multiplier}
        else:
            position[group.value] = size * sleeve.size_multiplier
    return {
        "kind": sleeve.kind, "side": sleeve.side.value,
        "groups": [group.value for group in sleeve.groups],
        "status_in_config": sleeve.status.value, "size_multiplier": sleeve.size_multiplier,
        "priority": sleeve.priority, "event_gap_filter": sleeve.event_gap_filter,
        "parameters": dict(sleeve.params),
        "position_size_fraction_of_equity": position,
    }


def simulate(config: Config, bars: Mapping[str, pd.DataFrame], *, start: date, end: date,
             cost_multiplier: float = 1.0, initial_equity: float = 100_000.0,
             now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """Back-test every sleeve alone, then the two books.  Returns one record
    per file name (without the extension), in configuration order."""
    benchmark = config.evaluation.benchmark
    close = bars[benchmark]["close"]
    groups = config.universe.groups()
    with_data = [symbol for symbol in groups if symbol in bars]
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    shared = {
        "generated_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "code_version": code_version(),
        "config_fingerprint": config.fingerprint(),
    }
    settings = {
        "start": start.isoformat(), "end": end.isoformat(),
        "data_source": DATA_SOURCE,
        "data_through": max(bars[symbol].index[-1] for symbol in with_data).date().isoformat(),
        "fills": "at the session close, worsened by the one-way cost",
        "one_way_cost_bps": to_jsonable(config.costs), "cost_multiplier": cost_multiplier,
        "initial_equity": initial_equity, "benchmark": benchmark,
        "universe": {
            "symbols_configured": len(groups), "symbols_with_data": len(with_data),
            "by_group": {group.value: sum(1 for symbol in with_data
                                          if groups[symbol][0] is group) for group in Group},
            "filters": to_jsonable(config.universe.filters),
        },
        "portfolio": to_jsonable(config.portfolio),
        "catastrophe_exit": to_jsonable(config.risk.catastrophe_exit),
        "risk_stops": "not applied in the back-test (daily loss stop and drawdown pause "
                      "act only in the live runner)",
    }

    def run(book: Config) -> dict[str, Any]:
        result = run_backtest(book, bars, start=start, end=end, initial_equity=initial_equity,
                              cost_multiplier=cost_multiplier)
        return _results(result, close)

    records: dict[str, dict[str, Any]] = {}
    for sleeve in config.sleeves:
        records[sleeve.name] = {
            "edge": sleeve.name, **shared,
            "configuration": _sleeve_settings(config, sleeve),
            "simulation": {"mode": "this edge alone, every other sleeve switched off",
                           **settings},
            "results": run(_only(config, {sleeve.name})),
        }
    enabled = [sleeve.name for sleeve in config.enabled_sleeves()]
    records[BOOK_AS_CONFIGURED] = {
        "edge": BOOK_AS_CONFIGURED, **shared,
        "configuration": {"sleeves": enabled},
        "simulation": {"mode": "the sleeves enabled in the configuration, together",
                       **settings},
        "results": run(config),
    }
    records[BOOK_ALL_EDGES] = {
        "edge": BOOK_ALL_EDGES, **shared,
        "configuration": {"sleeves": [sleeve.name for sleeve in config.sleeves]},
        "simulation": {"mode": "every sleeve switched on, together", **settings},
        "results": run(_only(config, None)),
    }
    return records


def _plain(value: Any) -> Any:
    """JSON-ready copy with undefined figures as null."""
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return to_jsonable(value)


def _cell(value: Any, pattern: str = "{:.1f}", scale: float = 1.0) -> str:
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return "n/a"
    return pattern.format(value * scale)


def summary_markdown(records: Mapping[str, Mapping[str, Any]]) -> str:
    """The generated overview table of a set of records."""
    first = next(iter(records.values()))
    sim = first["simulation"]
    lines = [
        "# Edge results",
        "",
        "Generated by `python -m book edges`. Do not edit by hand: run the command again.",
        "",
        f"- Window: {sim['start']} to {sim['end']} (data through {sim['data_through']})",
        f"- Generated: {first['generated_at']}, code `{first['code_version']}`, "
        f"configuration `{first['config_fingerprint']}`",
        f"- Universe: {sim['universe']['symbols_with_data']} of "
        f"{sim['universe']['symbols_configured']} symbols with data",
        f"- Fills {sim['fills']}; cost multiplier {sim['cost_multiplier']}",
        "",
        "Each edge runs alone, at its configured size. \"Excess\" is the trade's return "
        "minus SPY's return over the same days. t-statistics cluster trades by week of "
        "entry; below about 2 in absolute value a figure is not distinguishable from zero.",
        "",
        "| Edge | Status | Trades | Win % | Mean bps | t | Excess bps | t | CAGR % | Sharpe "
        "| Max DD % | Avg gross % | Alpha % | t |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, record in records.items():
        trades, equity = record["results"]["trades"], record["results"]["equity"]
        status = record["configuration"].get("status_in_config", "book")
        lines.append("| " + " | ".join([
            f"`{name}`", status, str(trades.get("n", 0)),
            _cell(trades.get("win_rate"), "{:.0f}", 100), _cell(trades.get("mean_pnl_bps")),
            _cell(trades.get("t")), _cell(trades.get("mean_excess_bps")),
            _cell(trades.get("excess_t")), _cell(equity.get("cagr"), "{:.2f}", 100),
            _cell(equity.get("sharpe"), "{:.2f}"), _cell(equity.get("max_drawdown"), "{:.1f}", 100),
            _cell(equity.get("avg_gross_exposure"), "{:.1f}", 100),
            _cell(equity.get("alpha_annual"), "{:.2f}", 100), _cell(equity.get("alpha_t")),
        ]) + " |")
    lines += ["", "One JSON file per row holds the edge's parameters, the simulation settings "
              "and the full results (by year, side, group and exit reason).", ""]
    return "\n".join(lines)


def write(records: Mapping[str, Mapping[str, Any]], folder: Path | str) -> list[Path]:
    """Write one JSON file per record and the summary; returns the paths."""
    target = Path(folder)
    target.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, record in records.items():
        path = target / f"{name}.json"
        path.write_text(json.dumps(_plain(record), indent=2) + "\n", encoding="utf-8")
        paths.append(path)
    summary = target / SUMMARY_FILE
    summary.write_text(summary_markdown(records), encoding="utf-8")
    return [*paths, summary]
