"""Day-by-day backtest that runs the same sleeves and the same portfolio
planner as the live runner.

Each session the sleeves decide on bars up to and including that day, the plan
is built by ``plan_book``, every order fills at that day's close plus an
assumed cost, and fills are attributed to lots by ``allocate_fill`` and
``allocate_cross``.  Nothing here re-implements a trading rule, so a backtest
result describes the code that trades.

Look-ahead: the frames handed to the sleeves are cut at ``end`` once, and the
sleeves read nothing dated after the session they are deciding (see
``book.sleeves.base``).  ``tests/test_backtest.py`` proves it by truncating
the input and comparing decisions.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Mapping

import pandas as pd

from .config import Config
from .models import (Action, Decision, FillAllocation, Group, Instrument, Lot,
                     SleeveContext)
from .portfolio import allocate_cross, allocate_fill, exposure, plan_book
from .sleeves import build_sleeves
from .stats import TRADING_DAYS, cluster_t, newey_west_alpha
from .universe import build_instruments

TRADE_COLUMNS = ("sleeve", "symbol", "group", "side", "qty", "entry_date", "exit_date",
                 "entry_price", "exit_price", "holding_days", "exit_reason", "pnl", "pnl_bps",
                 "benchmark_bps", "excess_bps")


@dataclass
class BacktestResult:
    trades: pd.DataFrame                    # one row per closed lot (TRADE_COLUMNS)
    equity: pd.Series                       # by session, after that day's fills
    exposure: pd.DataFrame                  # long and short fractions of equity by session
    decisions: list[tuple[date, Decision]]  # every decision, skips included
    open_lots: list[Lot]                    # lots still open after the last session
    initial_equity: float


def run_backtest(config: Config, bars: Mapping[str, pd.DataFrame], *, start: date, end: date,
                 initial_equity: float = 100_000.0, cost_multiplier: float = 1.0,
                 instruments: Mapping[str, Instrument] | None = None,
                 one_way_costs: Mapping[str, float] | None = None) -> BacktestResult:
    """Simulate the book over the benchmark's sessions in [start, end].

    Orders fill at the session close, worsened by a one-way cost times
    ``cost_multiplier``: the configured cost of the instrument's group, or,
    with ``one_way_costs`` (basis points by symbol and by group name, as
    ``costs.cost_model`` measures them from the journal), the symbol's
    measured cost, else its group's, else the configured one; shares crossed
    between sleeves change hands at the close itself.  A symbol without a bar
    on a session keeps its last price for valuation and does not trade.
    Bars before ``start`` are used as indicator history only.
    """
    sleeves = build_sleeves(config)
    sleeve_configs = {item.name: item for item in config.enabled_sleeves()}
    instruments = dict(instruments) if instruments is not None else build_instruments(
        config.universe)
    benchmark = config.evaluation.benchmark
    if benchmark not in bars:
        raise ValueError(f"no bars for the benchmark {benchmark}")
    last = pd.Timestamp(end)
    frames = {symbol: df.loc[:last] for symbol, df in bars.items()
              if symbol in instruments or symbol == benchmark}
    sessions = frames[benchmark].loc[pd.Timestamp(start):].index
    symbols = sorted(frames)
    closes = pd.DataFrame({symbol: frames[symbol]["close"].reindex(sessions)
                           for symbol in symbols}, index=sessions).to_numpy(dtype=float)
    one_way_cost = {Group.INDEX_ETF: config.costs.index_etf, Group.SECTOR_ETF:
                    config.costs.sector_etf, Group.STOCK: config.costs.stock}
    measured = dict(one_way_costs or {})

    cash = float(initial_equity)
    lots: dict[str, Lot] = {}
    opened_on: dict[str, int] = {}          # lot id -> index of its entry session
    last_price: dict[str, float] = {}
    trades: list[dict[str, Any]] = []
    decisions: list[tuple[date, Decision]] = []
    equity_curve: list[float] = []
    exposures: list[tuple[float, float]] = []

    def equity_now() -> float:
        return cash + sum(lot.signed_qty * last_price[lot.symbol] for lot in lots.values())

    for number, session in enumerate(sessions):
        day = session.date()
        today: dict[str, float] = {}
        for symbol, price in zip(symbols, closes[number]):
            if price == price:              # NaN marks a session without a bar
                today[symbol] = last_price[symbol] = price
        open_lots = list(lots.values())
        outputs = {
            sleeve.name: sleeve.evaluate(SleeveContext(
                day, frames, instruments,
                tuple(lot for lot in open_lots if lot.sleeve == sleeve.name)))
            for sleeve in sleeves}
        plan = plan_book(session_date=day, outputs=outputs, sleeves=sleeve_configs,
                         open_lots=open_lots, prices=last_price, instruments=instruments,
                         equity=equity_now(), portfolio=config.portfolio)
        decisions.extend((day, decision) for decision in plan.decisions)

        allocations: list[FillAllocation] = []
        for order in plan.orders:
            if order.symbol not in today:
                raise RuntimeError(f"{order.symbol} has no bar on {day} and cannot trade")
            close = today[order.symbol]
            sign = 1 if order.side == "buy" else -1
            group = instruments[order.symbol].group
            bps = measured.get(order.symbol, measured.get(group.value, one_way_cost[group]))
            cost = bps * cost_multiplier / 1e4
            fill = close * (1 + sign * cost)
            cash -= sign * order.qty * fill
            allocations.extend(allocate_fill(order, order.qty, fill, close))
        ordered = {order.symbol for order in plan.orders}
        crossed: dict[str, list[Decision]] = {}
        for decision in plan.decisions:
            if decision.action is not Action.SKIP and decision.symbol not in ordered:
                crossed.setdefault(decision.symbol, []).append(decision)
        for symbol, parts in crossed.items():
            allocations.extend(allocate_cross(parts, today[symbol]))

        for item in allocations:
            decision = item.decision
            if decision.action is Action.EXIT:
                lot = replace(lots.pop(decision.lot_id), exit_date=day, exit_price=item.price,
                              benchmark_exit_price=today[benchmark],
                              exit_reason=decision.reason)
                trades.append(_trade(lot, instruments, number - opened_on.pop(lot.lot_id)))
            else:
                lot_id = f"{day.isoformat()}/{decision.sleeve}/{decision.symbol}/" \
                         f"{decision.side.value}"
                lots[lot_id] = Lot(lot_id, decision.sleeve, decision.symbol, decision.side,
                                   item.qty, day, item.price,
                                   benchmark_entry_price=today[benchmark])
                opened_on[lot_id] = number
        equity = equity_now()
        equity_curve.append(equity)
        book = exposure(list(lots.values()), last_price, equity)
        exposures.append((book.long, book.short))

    return BacktestResult(
        trades=pd.DataFrame(trades, columns=list(TRADE_COLUMNS)),
        equity=pd.Series(equity_curve, index=sessions, dtype=float),
        exposure=pd.DataFrame(exposures, index=sessions, columns=["long", "short"], dtype=float),
        decisions=decisions, open_lots=list(lots.values()),
        initial_equity=float(initial_equity))


def _trade(lot: Lot, instruments: Mapping[str, Instrument], holding_days: int) -> dict[str, Any]:
    """One closed lot as a trade row.  Prices include costs, so the P&L is net."""
    sign = lot.side.sign
    pnl_bps = sign * (lot.exit_price / lot.entry_price - 1.0) * 1e4
    benchmark_bps = (lot.benchmark_exit_price / lot.benchmark_entry_price - 1.0) * 1e4
    return {
        "sleeve": lot.sleeve, "symbol": lot.symbol,
        "group": instruments[lot.symbol].group.value, "side": lot.side.value, "qty": lot.qty,
        "entry_date": lot.entry_date, "exit_date": lot.exit_date,
        "entry_price": lot.entry_price, "exit_price": lot.exit_price,
        "holding_days": holding_days, "exit_reason": lot.exit_reason,
        "pnl": sign * lot.qty * (lot.exit_price - lot.entry_price), "pnl_bps": pnl_bps,
        "benchmark_bps": benchmark_bps, "excess_bps": pnl_bps - sign * benchmark_bps,
    }


def summarise(result: BacktestResult, benchmark_close: pd.Series) -> dict[str, Any]:
    """Headline statistics of a backtest.

    Returns are daily and close to close; Sharpe uses a zero risk-free rate.
    Alpha and beta come from a regression on the benchmark's daily returns
    with a Newey-West t-statistic (lag 5).  Per-sleeve t-statistics cluster
    trades by the ISO week of entry, because trades opened in the same week
    share the same market move.  Undefined figures are NaN.
    """
    equity = result.equity
    nan = float("nan")
    if len(equity) == 0:
        return {"sessions": 0, "trades": 0, "sleeves": {}}
    returns = equity / equity.shift(1).fillna(result.initial_equity) - 1.0
    years = len(returns) / TRADING_DAYS
    growth = float(equity.iloc[-1]) / result.initial_equity
    deviation = float(returns.std(ddof=1)) if len(returns) > 1 else nan
    peak = equity.cummax().clip(lower=result.initial_equity)
    by_year = (1.0 + returns).groupby(returns.index.year).prod() - 1.0
    market = benchmark_close.pct_change().reindex(returns.index)
    try:
        regression = newey_west_alpha(returns, market, lag=5)
    except ValueError:
        regression = {"alpha_annual": nan, "beta": nan, "t_alpha": nan}
    trades = result.trades
    summary: dict[str, Any] = {
        "start": equity.index[0].date().isoformat(),
        "end": equity.index[-1].date().isoformat(),
        "sessions": len(equity),
        "final_equity": float(equity.iloc[-1]),
        "cagr": growth ** (1.0 / years) - 1.0 if growth > 0 else -1.0,
        "annual_vol": deviation * math.sqrt(TRADING_DAYS),
        "sharpe": (float(returns.mean()) / deviation * math.sqrt(TRADING_DAYS)
                   if deviation and deviation > 0 else nan),
        "max_drawdown": float((equity / peak - 1.0).min()),
        "worst_year": int(by_year.idxmin()),
        "worst_year_return": float(by_year.min()),
        "beta": regression["beta"],
        "alpha_annual": regression["alpha_annual"],
        "alpha_t": regression["t_alpha"],
        "trades": len(trades),
        "trades_per_year": len(trades) / years,
        "avg_long_exposure": float(result.exposure["long"].mean()),
        "avg_short_exposure": float(result.exposure["short"].mean()),
        "avg_gross_exposure": float(result.exposure.sum(axis=1).mean()),
        "sleeves": {},
    }
    for name, rows in trades.groupby("sleeve", sort=True):
        weeks = [tuple(day.isocalendar())[:2] for day in rows["entry_date"]]
        mean, t, clusters = cluster_t(rows["pnl_bps"], weeks)
        excess, excess_t, _ = cluster_t(rows["excess_bps"], weeks)
        summary["sleeves"][name] = {
            "n": len(rows), "mean_pnl_bps": mean, "win_rate": float((rows["pnl"] > 0).mean()),
            "t": t, "mean_excess_bps": excess, "excess_t": excess_t, "weeks": clusters,
        }
    return summary
