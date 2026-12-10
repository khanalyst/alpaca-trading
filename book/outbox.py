"""The outbox: two JSON packets per session, the trader's only interface to
the analyst service (build contract, section 8).

``decision.json`` is written by the close run, ``close.json`` by the reconcile
run, both atomically under ``<runtime_dir>/outbox/<session date>/``.  The
packets are a read-only copy of what the journal already holds; nothing reads
them back into the trader.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from .config import Config
from .costs import order_costs
from .execution import CLOSE_KIND, Mismatch, order_kind
from .interfaces import MarketData
from .models import (UTC, AccountSnapshot, Action, BookPlan, Exposure, Instrument, Lot, Quote,
                     RiskMode)
from .store import Store, atomic_write_json

log = logging.getLogger(__name__)

SCHEMA = 1
NEWS_WINDOW = timedelta(hours=72)
EQUITY_TAIL = 30
_EVENT_MARKER = "close_packet_events"


def packet_path(store: Store, session_date: date, kind: str) -> Path:
    return store.runtime_dir / "outbox" / session_date.isoformat() / f"{kind}.json"


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _account(account: AccountSnapshot | None) -> dict[str, float | None]:
    if account is None:
        return {"equity": None, "cash": None, "last_equity": None}
    return {"equity": account.equity, "cash": account.cash, "last_equity": account.last_equity}


def _exposure(exposure: Exposure | None) -> dict[str, float | None]:
    if exposure is None:
        return {"long": None, "short": None}
    return {"long": exposure.long, "short": exposure.short}


def holding_days(lot: Lot, sessions: Sequence[date] | None = None) -> int:
    """Sessions strictly after the entry date up to and including the exit
    date.  Counted on ``sessions`` when it covers the lot's life, otherwise on
    weekdays (which overstates a holding period that spans a market holiday)."""
    if lot.exit_date is None:
        return 0
    if sessions and min(sessions) <= lot.entry_date and max(sessions) >= lot.exit_date:
        return sum(1 for day in sessions if lot.entry_date < day <= lot.exit_date)
    return int(np.busday_count(lot.entry_date, lot.exit_date))


def trade_row(lot: Lot, sessions: Sequence[date] | None = None) -> dict[str, Any]:
    """A closed lot as the packet and the reports show it.  ``pnl_bps`` is
    signed in the lot's favour; ``excess_bps`` takes off the benchmark's move
    over the same sessions, signed the same way."""
    sign = lot.side.sign
    pnl_bps = sign * (lot.exit_price / lot.entry_price - 1.0) * 1e4
    benchmark_bps = None
    if lot.benchmark_entry_price and lot.benchmark_exit_price:
        benchmark_bps = (lot.benchmark_exit_price / lot.benchmark_entry_price - 1.0) * 1e4
    return {"lot_id": lot.lot_id, "sleeve": lot.sleeve, "symbol": lot.symbol,
            "side": lot.side.value, "qty": lot.qty, "entry_date": lot.entry_date.isoformat(),
            "entry_price": lot.entry_price, "exit_date": lot.exit_date.isoformat(),
            "exit_price": lot.exit_price, "exit_reason": lot.exit_reason,
            "holding_days": holding_days(lot, sessions),
            "pnl": sign * lot.qty * (lot.exit_price - lot.entry_price), "pnl_bps": pnl_bps,
            "benchmark_bps": benchmark_bps,
            "excess_bps": None if benchmark_bps is None else pnl_bps - sign * benchmark_bps}


def schedule_completeness(store: Store, sessions: Sequence[date], through: date) -> dict[str, Any]:
    """Sessions on the calendar from the first close run up to ``through``
    against the close runs that completed."""
    runs = store.list_runs("close")
    if not runs:
        return {"sessions_expected": 0, "close_runs_completed": 0, "missed_sessions": []}
    first = date.fromisoformat(runs[0]["session_date"])
    expected = [day for day in sessions if first <= day <= through]
    completed = {row["session_date"] for row in runs if row["status"] == "completed"}
    done = [day for day in expected if day.isoformat() in completed]
    return {"sessions_expected": len(expected), "close_runs_completed": len(done),
            "missed_sessions": [day.isoformat() for day in expected
                                if day.isoformat() not in completed]}


def _news(data: MarketData, symbols: Sequence[str], generated_at: datetime,
          limit: int) -> dict[str, list[dict[str, str]]]:
    """Headlines of the 72 hours before the packet, never later.  News is
    context for the analyst only: any failure gives an empty object."""
    if not symbols:
        return {}
    start = generated_at - NEWS_WINDOW
    try:
        found = data.news(list(symbols), start, generated_at, limit_per_symbol=limit)
        out: dict[str, list[dict[str, str]]] = {}
        for symbol in symbols:
            items = [item for item in found.get(symbol, ())
                     if start <= item.created_at <= generated_at][:limit]
            if items:
                out[symbol] = [{"headline": item.headline, "summary": item.summary,
                                "source": item.source, "created_at": _stamp(item.created_at),
                                "url": item.url} for item in items]
        return out
    except Exception as exc:  # noqa: BLE001 - news must never delay or fail a run
        log.warning("news unavailable for the decision packet (%s)", type(exc).__name__)
        return {}


def _wants_news(action: Action, reason: str) -> bool:
    """Entries, and entries the planner refused for a cap or the spread."""
    if action in (Action.ENTER_LONG, Action.ENTER_SHORT):
        return True
    return action is Action.SKIP and (reason.startswith("cap_") or reason == "spread_too_wide")


def write_decision_packet(store: Store, *, session_date: date, generated_at: datetime,
                          run_id: str, config: Config, code_version: str, risk_mode: RiskMode,
                          account: AccountSnapshot, plan: BookPlan,
                          instruments: Mapping[str, Instrument], quotes: Mapping[str, Quote],
                          order_ids: Mapping[str, str], data: MarketData) -> Path:
    """Write ``decision.json`` for the close run and return its path."""
    day = session_date.isoformat()
    decisions = []
    for item in plan.decisions:
        instrument, quote = instruments.get(item.symbol), quotes.get(item.symbol)
        traded = item.action is not Action.SKIP
        decisions.append({
            "decision_id": f"{day}/{item.sleeve}/{item.symbol}/{item.action.value}",
            "sleeve": item.sleeve, "symbol": item.symbol,
            "group": instrument.group.value if instrument else None,
            "sector": instrument.sector if instrument else None,
            "action": item.action.value, "side": item.side.value, "qty": item.qty,
            "ref_price": item.ref_price, "reason": item.reason, "detail": item.detail,
            "strength": item.strength, "signal": dict(item.signal), "lot_id": item.lot_id,
            "client_order_id": order_ids.get(item.symbol) if traded else None,
            "bid": quote.bid if quote else None, "ask": quote.ask if quote else None,
            "spread_bps": quote.spread_bps if quote else None})
    orders = [{"client_order_id": row["client_order_id"], "symbol": row["symbol"],
               "side": row["side"], "qty": row["qty"], "type": row["type"],
               "time_in_force": row["time_in_force"], "limit_price": row["limit_price"],
               "ref_price": row["ref_price"], "status": row["status"]}
              for row in store.orders(session_date)
              if order_kind(row["client_order_id"]) == CLOSE_KIND]
    news_symbols = sorted({item.symbol for item in plan.decisions
                           if _wants_news(item.action, item.reason)})
    packet = {
        "schema": SCHEMA, "kind": "decision", "session_date": day,
        "generated_at": _stamp(generated_at), "run_id": run_id,
        "config_fingerprint": config.fingerprint(), "code_version": code_version,
        "risk_mode": risk_mode.value, "account": _account(account),
        "exposure_before": _exposure(plan.exposure_before),
        "exposure_after": _exposure(plan.exposure_after),
        "sleeves": [{"name": item.name, "kind": item.kind, "side": item.side.value,
                     "status": item.status.value, "size_multiplier": item.size_multiplier}
                    for item in config.sleeves],
        "decisions": decisions, "orders": orders,
        "news": _news(data, news_symbols, generated_at, config.llm.news_items_per_symbol)}
    path = packet_path(store, session_date, "decision")
    atomic_write_json(path, packet)
    return path


def _events_since_last_packet(store: Store, session_date: date) -> list[dict[str, Any]]:
    """Journal events after the previous session's close packet.  Rewriting
    the packet of the same session starts from the same event again."""
    marker = store.get_state(_EVENT_MARKER) or {}
    day = session_date.isoformat()
    after = marker.get("after", 0) if marker.get("session") == day else marker.get("upto", 0)
    rows = [row for row in store.events() if row["id"] > after]
    store.set_state(_EVENT_MARKER, {"session": day, "after": after,
                                    "upto": max([after] + [row["id"] for row in rows])})
    return [{"ts": row["ts"], "level": row["level"], "kind": row["kind"],
             "message": row["message"]} for row in rows]


def write_close_packet(store: Store, *, session_date: date, generated_at: datetime, run_id: str,
                       risk_mode: RiskMode, account: AccountSnapshot | None,
                       exposure: Exposure | None, prices: Mapping[str, float],
                       mismatches: Sequence[Mismatch], sessions: Sequence[date]) -> Path:
    """Write ``close.json`` for the reconcile run and return its path.
    ``prices`` are the closes used to mark the open lots; ``sessions`` is the
    broker calendar since the first close run.  ``account`` and ``exposure``
    are None when the session's close is no longer known (a catch-up run with
    no close mark); their figures are then null."""
    orders = []
    for row in store.orders(session_date):
        costs = order_costs(row)
        orders.append({
            "client_order_id": row["client_order_id"], "symbol": row["symbol"],
            "side": row["side"], "qty": row["qty"], "filled_qty": row["filled_qty"],
            "filled_avg_price": row["filled_avg_price"], "status": row["status"],
            "ref_price": row["ref_price"], "official_close": row["official_close"],
            "slippage_bps_vs_ref": costs["slippage_bps_vs_ref"],
            "slippage_bps_vs_close": costs["slippage_bps_vs_close"],
            "reject_reason": row["reject_reason"]})
    open_now = store.open_lots()
    closed_today = [lot for lot in store.closed_lots(since=session_date)
                    if lot.exit_date == session_date]

    def opened(lot: Lot) -> dict[str, Any]:
        return {"lot_id": lot.lot_id, "sleeve": lot.sleeve, "symbol": lot.symbol,
                "side": lot.side.value, "qty": lot.qty, "entry_date": lot.entry_date.isoformat(),
                "entry_price": lot.entry_price}

    def marked(lot: Lot) -> dict[str, Any]:
        last = float(prices.get(lot.symbol) or lot.entry_price)
        return {**opened(lot), "last_price": last,
                "unrealised_bps": lot.side.sign * (last / lot.entry_price - 1.0) * 1e4}

    packet = {
        "schema": SCHEMA, "kind": "close", "session_date": session_date.isoformat(),
        "generated_at": _stamp(generated_at), "run_id": run_id, "risk_mode": risk_mode.value,
        "account": _account(account), "exposure": _exposure(exposure), "orders": orders,
        "opened_lots": [opened(lot) for lot in (*open_now, *closed_today)
                        if lot.entry_date == session_date],
        "closed_lots": [trade_row(lot, sessions) for lot in closed_today],
        "open_lots": [marked(lot) for lot in open_now],
        "events": _events_since_last_packet(store, session_date),
        "reconciliation": {"ok": not mismatches,
                           "mismatches": [{"symbol": item.symbol, "journal_qty": item.journal_qty,
                                           "broker_qty": item.broker_qty}
                                          for item in mismatches]},
        "schedule": schedule_completeness(store, sessions, session_date),
        "equity_tail": [{"session_date": row["session_date"], "equity": row["equity"]}
                        for row in store.equity_closes()[-EQUITY_TAIL:]]}
    path = packet_path(store, session_date, "close")
    atomic_write_json(path, packet)
    return path
