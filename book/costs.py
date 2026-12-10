"""Measured execution cost, from the journal's own orders.

The backtest assumes every order fills at the official close, worsened by a
fixed one-way cost per instrument group (``config.costs``).  This module
measures what the fills actually cost against that same yardstick, so the
assumption can be checked and, once there are enough fills, replaced:
``cost_model`` feeds ``backtest --measured-costs``.
"""

from __future__ import annotations

import statistics
from typing import Any, Mapping

from .config import Config
from .models import Group
from .store import Store


def _bps(fill: float | None, reference: float | None, side: str) -> float | None:
    """How much worse than ``reference`` the fill was, in basis points:
    paying more on a buy or receiving less on a sell is positive."""
    if not fill or not reference or reference <= 0:
        return None
    sign = 1.0 if side == "buy" else -1.0
    return sign * (fill / reference - 1.0) * 1e4


def order_costs(order_row: Mapping[str, Any]) -> dict[str, float | None]:
    """Cost figures of one journalled order (a row of ``Store.orders``).

    ``half_spread_bps`` is the quoted half-spread at decision time.
    ``slippage_bps_vs_ref`` compares the average fill with the reference
    price at decision time, ``slippage_bps_vs_close`` with the official
    close.  Positive is worse, whatever the side; an unfilled order or a
    missing reference gives None.
    """
    bid, ask = order_row.get("bid"), order_row.get("ask")
    half_spread = None
    if bid and ask and ask >= bid:
        half_spread = (ask - bid) / (ask + bid) * 1e4
    fill = order_row.get("filled_avg_price") if order_row.get("filled_qty") else None
    side = order_row["side"]
    return {"half_spread_bps": half_spread,
            "slippage_bps_vs_ref": _bps(fill, order_row.get("ref_price"), side),
            "slippage_bps_vs_close": _bps(fill, order_row.get("official_close"), side)}


def assumed_costs(config: Config) -> dict[str, float]:
    """The configured one-way cost assumption per group, in basis points."""
    return {Group.INDEX_ETF.value: config.costs.index_etf,
            Group.SECTOR_ETF.value: config.costs.sector_etf, Group.STOCK.value: config.costs.stock}


def _realised(store: Store,
              config: Config) -> tuple[dict[str, list[float]], dict[str, list[float]]]:
    """Realised one-way cost of every filled order, by symbol and by group:
    the slippage against the official close, which is what the backtest's
    cost assumption stands for."""
    groups = config.universe.groups()
    by_symbol: dict[str, list[float]] = {}
    by_group: dict[str, list[float]] = {}
    for row in store.orders():
        cost = order_costs(row)["slippage_bps_vs_close"]
        if cost is None:
            continue
        by_symbol.setdefault(row["symbol"], []).append(cost)
        if row["symbol"] in groups:
            by_group.setdefault(groups[row["symbol"]][0].value, []).append(cost)
    return by_symbol, by_group


def cost_model(store: Store, config: Config, *, min_fills: int = 20) -> dict[str, float]:
    """One-way cost in basis points for every group and every traded symbol.

    A symbol with at least ``min_fills`` fills gets its own median realised
    cost; otherwise it takes its group's median when the group has enough
    fills, and otherwise the configured assumption.  Groups are keyed by
    their name ("index_etf", "sector_etf", "stock").
    """
    by_symbol, by_group = _realised(store, config)
    assumed = assumed_costs(config)
    model = {group: statistics.median(by_group[group])
             if len(by_group.get(group, ())) >= min_fills else assumed[group] for group in assumed}
    groups = config.universe.groups()
    for symbol, costs in sorted(by_symbol.items()):
        if len(costs) >= min_fills:
            model[symbol] = statistics.median(costs)
        elif symbol in groups:
            model[symbol] = model[groups[symbol][0].value]
    return model


def compare_with_assumption(store: Store, config: Config, *,
                            min_fills: int = 20) -> list[dict[str, Any]]:
    """One row per group: fills, median and mean realised cost, the assumed
    cost, their ratio, and whether the measurement has enough fills to be
    used in place of the assumption."""
    _, by_group = _realised(store, config)
    rows = []
    for group, assumed in assumed_costs(config).items():
        costs = by_group.get(group, [])
        median = statistics.median(costs) if costs else None
        rows.append({"group": group, "fills": len(costs), "median_bps": median,
                     "mean_bps": statistics.fmean(costs) if costs else None,
                     "assumed_bps": assumed,
                     "ratio": median / assumed if median is not None and assumed > 0 else None,
                     "measured": len(costs) >= min_fills})
    return rows
