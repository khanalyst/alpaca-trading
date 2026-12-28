"""Command line of the paper-trading book: ``python -m book <command>``.

The collaborators (broker, market data, journal, alerts) are built in one
place, ``build_context``, so that tests can hand in the simulator instead.
Exit codes: 0 success, 1 operational failure, 2 usage or configuration error.
An error prints one line; ``--debug`` shows the traceback instead.

Only a paper account can be reached: ``book.alpaca`` refuses anything else,
and the two commands that place orders by hand also need ``--confirm PAPER``.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
import threading
import time as time_module
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import costs as cost_model
from . import execution, report, risk, runner
from .alerts import NullNotifier, build_notifier
from .alpaca import (BrokerError, BrokerRejected, CredentialsError, PaperLockError, connect,
                     load_credentials)
from .backtest import run_backtest, summarise
from . import edges as edge_results
from . import research as research_loop
from .config import Config, ConfigError, load_config, runtime_dir
from .interfaces import Broker, MarketData, Notifier
from .models import NEW_YORK, UTC, BrokerOrder, OrderRequest, RiskMode, Side, to_jsonable
from .public_data import load_daily
from .store import Store, StoreError
from .version import code_version
from .watchdog import check_heartbeat

log = logging.getLogger(__name__)

CONFIRM_WORD = "PAPER"
SMOKE_CLS_KEY = "smoke_cls"            # journal state: the last answer to a cls smoke order
ADOPT_REASON = "operator_adopt"
FLATTEN_REASON = "operator_flatten"
_NEEDS_CONFIRM = ("paper-smoke", "flatten")
_JOURNAL_ONLY = ("pause", "kill", "unkill", "alert-test")
_TRADES_BY_HAND = ("paper-smoke", "flatten", "adopt")    # run under the journal's lock
_POLL_SECONDS = 2.0


class UsageError(Exception):
    """Wrong invocation or configuration: exit code 2."""


class Failure(Exception):
    """The command could not do its work: exit code 1."""


@dataclass
class Context:
    """Everything a command works with.  ``broker`` and ``data`` are None for
    the commands that only touch the journal."""

    config: Config
    store: Store
    notifier: Notifier
    broker: Broker | None = None
    data: MarketData | None = None
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    sleep: Callable[[float], None] = time_module.sleep
    stop: threading.Event = field(default_factory=threading.Event)

    def deps(self) -> dict[str, Any]:
        return {"broker": self.broker, "data": self.data, "store": self.store,
                "notifier": self.notifier, "config": self.config}

    def today(self) -> date:
        return self.now().astimezone(NEW_YORK).date()


def build_context(config: Config, env: Mapping[str, str] = os.environ, *,
                  offline: bool = False, config_path: str | Path = "config.yaml") -> Context:
    """Build the collaborators.  The broker comes first, so that a missing
    credential leaves no file behind; ``offline`` skips it altogether."""
    broker, data = (None, None) if offline else connect(config, env)
    return Context(config, Store(runtime_dir(config, env, config_path)), build_notifier(env),
                   broker, data)


def _session_now(ctx: Context):
    """(now, the session in progress); refuses when the market is not open."""
    now = ctx.now()
    session = runner.todays_session(ctx.broker, now)
    if session is None or not session.open <= now < session.close:
        raise Failure("refused: the market session is not open")
    return now, session


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    cells = [[str(item) for item in row] for row in [headers, *rows]]
    widths = [max(len(row[index]) for row in cells) for index in range(len(headers))]
    return "\n".join(
        "  " + "  ".join(item.ljust(width) for item, width in zip(row, widths)).rstrip()
        for row in cells)


def _announce(ctx: Context, change: risk.Transition) -> None:
    print(f"Risk mode {change.previous.value} -> {change.mode.value}: {change.reason}")
    ctx.notifier.send(change.level, f"Risk mode {change.mode.value}", change.reason)


# --------------------------------------------------------------------------
# doctor
# --------------------------------------------------------------------------

def doctor(args: argparse.Namespace, env: Mapping[str, str], build: Callable[..., Context]) -> int:
    """Preflight without orders.  Every check prints one line; any failure
    makes the exit code 1."""
    failures = 0
    box: dict[str, Any] = {}

    def check(name: str, probe: Callable[[], str], *needs: str) -> None:
        nonlocal failures
        if any(key not in box for key in needs):
            print(f"[skip] {name}: needs an earlier check")
            failures += 1
            return
        try:
            print(f"[ ok ] {name}: {probe()}")
        except Exception as exc:  # noqa: BLE001 - a failed probe is the finding
            if args.debug:
                raise
            failures += 1
            print(f"[FAIL] {name}: {type(exc).__name__}: {exc}")

    def configuration() -> str:
        box["config"] = config = load_config(_config_path(args, env))
        return (f"{_config_path(args, env)} loads, mode {config.mode}, "
                f"{len(config.enabled_sleeves())} sleeves, {len(config.universe.groups())} symbols")

    def credentials() -> str:
        load_credentials(env)
        return "present (values are never shown)"

    def connection() -> str:
        box["ctx"] = ctx = build(box["config"], env, config_path=_config_path(args, env))
        if not ctx.broker.is_paper():
            raise PaperLockError("the trading client does not point at the paper API")
        return "trading client points at the paper API"

    def account() -> str:
        found = box["ctx"].broker.account()
        shorts = any(item.side is Side.SHORT for item in box["config"].enabled_sleeves())
        if found.trading_blocked:
            raise Failure("trading is blocked on the account")
        if shorts and not found.shorting_enabled:
            raise Failure("short sleeves are enabled but the account cannot sell short")
        return (f"equity {found.equity:,.2f}, buying power {found.buying_power:,.2f}, shorting "
                f"{'enabled' if found.shorting_enabled else 'disabled'}")

    def calendar() -> str:
        ctx = box["ctx"]
        clock = ctx.broker.clock()
        today = clock.now.astimezone(NEW_YORK).date()
        days = ctx.broker.calendar(today, today + timedelta(days=10))
        if not days:
            raise Failure("the calendar shows no session in the next ten days")
        return (f"market {'open' if clock.is_open else 'closed'}, next session "
                f"{days[0].session_date} closing {days[0].close:%H:%M} New York")

    def quote() -> str:
        ctx, symbol = box["ctx"], box["config"].evaluation.benchmark
        found = ctx.data.latest_quotes([symbol]).get(symbol)
        if found is None:
            raise Failure(f"no quote for {symbol} on the {box['config'].data.feed} feed")
        age = (ctx.now() - found.timestamp).total_seconds()
        return f"{symbol} {found.bid:.2f} / {found.ask:.2f}, {int(age)} s old"

    def daily_bar() -> str:
        ctx, symbol = box["ctx"], box["config"].evaluation.benchmark
        frame = ctx.data.daily_bars([symbol], ctx.today() - timedelta(days=10),
                                    ctx.today()).get(symbol)
        if frame is None or not len(frame):
            raise Failure(f"no daily bar for {symbol} on the "
                          f"{box['config'].data.history_feed} feed")
        used = getattr(ctx.data, "last_history_feed", box["config"].data.history_feed)
        if used != box["config"].data.history_feed:
            raise Failure(f"daily history came from the {used} feed, not "
                          f"{box['config'].data.history_feed}; its volumes are a fraction of the "
                          "tape, so the dollar-volume filter would refuse most stocks")
        return (f"{symbol} closed at {float(frame['close'].iloc[-1]):.2f} on "
                f"{frame.index[-1].date()}")

    def assets() -> str:
        symbols = sorted(box["config"].universe.groups())
        flags = box["ctx"].broker.asset_flags(symbols)
        if not flags:
            raise Failure("the broker returned no asset flags")
        untradable = [name for name in symbols if name not in flags or not flags[name].tradable]
        unshortable = [name for name in symbols if name in flags and not flags[name].shortable]
        hard = [name for name in symbols if name in flags and flags[name].shortable
                and not flags[name].easy_to_borrow]
        return (f"{len(symbols)} symbols, {len(untradable)} not tradable, {len(unshortable)} not "
                f"shortable, {len(hard)} hard to borrow")

    def runtime() -> str:
        folder = box["ctx"].store.runtime_dir
        probe = folder / ".doctor"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return f"{folder} is writable"

    def alerts() -> str:
        notifier = box["ctx"].notifier
        if isinstance(notifier, NullNotifier):
            raise Failure("no alert channel is configured (BOOK_ALERT_NTFY_URL, "
                          "BOOK_ALERT_TELEGRAM_TOKEN with BOOK_ALERT_TELEGRAM_CHAT_ID, or "
                          "BOOK_ALERT_WEBHOOK_URL)")
        return ", ".join(getattr(notifier, "channel_names", ())) or type(notifier).__name__

    check("configuration", configuration)
    check("credentials", credentials)
    check("paper endpoint", connection, "config")
    for name, probe in (("account", account), ("clock and calendar", calendar),
                        ("quote", quote), ("daily bar", daily_bar), ("asset flags", assets),
                        ("runtime directory", runtime), ("alert channels", alerts)):
        check(name, probe, "ctx")
    if "ctx" in box:
        box["ctx"].store.close()
    print("All checks passed. No order was sent." if not failures
          else f"{failures} check(s) failed. No order was sent.")
    return 1 if failures else 0


# --------------------------------------------------------------------------
# Hand-placed paper orders: paper-smoke and flatten
# --------------------------------------------------------------------------

def _free_order_id(ctx: Context, day: date, kind: str, symbol: str, side: str) -> str:
    for retry in range(10):
        order_id = execution.client_order_id(day, kind, symbol, side, retry)
        if ctx.broker.get_order(order_id) is None:
            return order_id
    raise Failure(f"too many {kind} orders in {symbol} today")


def _wait(ctx: Context, order_id: str, seconds: float) -> BrokerOrder | None:
    """Poll until the order is finished or ``seconds`` have passed."""
    waited = 0.0
    while True:
        order = ctx.broker.get_order(order_id)
        if (order is not None and order.is_terminal) or waited >= seconds:
            return order
        ctx.sleep(_POLL_SECONDS)
        waited += _POLL_SECONDS


def _limit_round_trip(ctx: Context, day: date, symbol: str, side: str, qty: int,
                      seconds: float) -> BrokerOrder:
    """Send one marketable limit day order, remember it as a smoke order,
    wait for the fill and cancel what is left when it does not come."""
    quote = ctx.data.latest_quotes([symbol]).get(symbol)
    if quote is None:
        raise Failure(f"no quote for {symbol}; nothing was sent")
    price = execution.marketable_limit(side, quote, quote.mid,
                                       ctx.config.execution.limit_offset_bps)
    order_id = _free_order_id(ctx, day, execution.SMOKE_KIND, symbol, side)
    smoke = list(ctx.store.get_state(execution.SMOKE_ORDERS_KEY) or [])
    ctx.store.set_state(execution.SMOKE_ORDERS_KEY, [*smoke, order_id])
    try:
        ctx.broker.submit(OrderRequest(order_id, symbol, side, qty, "limit", "day", price))
    except BrokerRejected as exc:
        ctx.store.set_state(execution.SMOKE_ORDERS_KEY, smoke)
        raise Failure(f"the {side} order was rejected: {exc.reason}") from exc
    order = _wait(ctx, order_id, seconds)
    if order is None or order.is_open:
        ctx.broker.cancel(order_id)
        order = _wait(ctx, order_id, 10.0)
    if order is None or order.filled_qty < qty:
        got = order.filled_qty if order else 0
        raise Failure(f"the {side} limit order at {price:.2f} filled {got} of {qty} within "
                      f"{int(seconds)} s and was cancelled; check the account")
    print(f"{side} {order.filled_qty} {symbol} at {order.filled_avg_price:.2f} "
          f"(limit {price:.2f}, order {order_id})")
    return order


def _smoke_holdings(ctx: Context) -> dict[str, int]:
    """Net shares per symbol held through smoke orders.  Finished orders that
    net to nothing are dropped from the list; a working one is an error."""
    held: dict[str, int] = {}
    for order_id in ctx.store.get_state(execution.SMOKE_ORDERS_KEY) or []:
        order = ctx.broker.get_order(order_id)
        if order is None:
            continue
        if order.is_open:
            raise Failure(f"the smoke order {order_id} is still working; wait for it to finish")
        held[order.symbol] = held.get(order.symbol, 0) + (
            order.filled_qty if order.side == "buy" else -order.filled_qty)
    held = {symbol: qty for symbol, qty in held.items() if qty}
    if not held:
        ctx.store.set_state(execution.SMOKE_ORDERS_KEY, [])
    return held


def _sell_smoke_leftovers(ctx: Context, day: date, seconds: float) -> None:
    for symbol, qty in sorted(_smoke_holdings(ctx).items()):
        if qty > 0:
            print(f"Selling {qty} {symbol} left by an earlier smoke run.")
            _limit_round_trip(ctx, day, symbol, "sell", qty, seconds)
    _smoke_holdings(ctx)


def paper_smoke(args: argparse.Namespace, ctx: Context) -> int:
    now, session = _session_now(ctx)
    day, symbol = session.session_date, args.symbol.upper()
    _sell_smoke_leftovers(ctx, day, args.timeout)
    if not args.cls:
        _limit_round_trip(ctx, day, symbol, "buy", 1, args.timeout)
        _limit_round_trip(ctx, day, symbol, "sell", 1, args.timeout)
        _smoke_holdings(ctx)
        ctx.store.log_event("info", "paper_smoke", f"Smoke round trip in {symbol} completed.")
        print("Smoke test passed: one share bought and sold on the paper account.")
        return 0
    if not execution.in_cls_window(now, session, ctx.config.execution):
        raise Failure("refused: market-on-close orders are only accepted from the open until "
                      f"{ctx.config.execution.moc_cutoff_minutes_before_close} minutes before "
                      "the close")
    order_id = _free_order_id(ctx, day, execution.SMOKE_KIND, symbol, "buy")
    smoke = list(ctx.store.get_state(execution.SMOKE_ORDERS_KEY) or [])
    ctx.store.set_state(execution.SMOKE_ORDERS_KEY, [*smoke, order_id])
    answer = {"session": day.isoformat(), "symbol": symbol, "order_id": order_id}
    try:
        order = ctx.broker.submit(OrderRequest(order_id, symbol, "buy", 1, "market", "cls"))
    except BrokerRejected as exc:
        ctx.store.set_state(execution.SMOKE_ORDERS_KEY, smoke)
        ctx.store.set_state(SMOKE_CLS_KEY, {**answer, "accepted": False, "reason": exc.reason})
        ctx.store.log_event("warning", "paper_smoke",
                            f"The account refused a market-on-close order: {exc.reason}")
        print(f"The account REFUSED the market-on-close order: {exc.reason}")
        print("Set execution.style to limit_near_close in config.yaml before starting the "
              "service.")
        return 0
    ctx.store.set_state(SMOKE_CLS_KEY, {**answer, "accepted": True, "status": order.status})
    ctx.store.log_event("info", "paper_smoke",
                        f"The account accepted a market-on-close order ({order_id}).")
    print(f"The account ACCEPTED the market-on-close order {order_id} (status {order.status}).")
    print(f"One share of {symbol} will be bought at today's close. It will be sold by the next "
          "smoke run or by `flatten`. Until then nothing else is traded in that symbol today, "
          "so prefer a symbol outside the universe while the service is running.")
    return 0


def flatten(args: argparse.Namespace, ctx: Context) -> int:
    now, session = _session_now(ctx)
    day, store = session.session_date, ctx.store
    mode = risk.current_mode(store, day)
    if mode is RiskMode.KILLED:
        raise Failure("the runner is killed and sends no order of any kind; use unkill first")
    if mode in (RiskMode.RUNNING, RiskMode.DAILY_LOSS_STOP):
        _announce(ctx, risk.pause(store, "operator flatten"))
    working = {order.symbol for order in ctx.broker.open_orders()}
    lots = store.open_lots()
    # A lot whose symbol does not reconcile is left alone: selling it could open a short.
    breaks = [item for item in execution.reconcile_positions(
        store, ctx.broker, include_unsettled=True, since=day)
        if item.symbol in {lot.symbol for lot in lots}]
    busy = sorted({lot.symbol for lot in lots} & working)
    lots = [lot for lot in lots
            if lot.symbol not in working | {item.symbol for item in breaks}]
    symbols = sorted({lot.symbol for lot in lots} | {ctx.config.evaluation.benchmark})
    prices = {symbol: bar.last
              for symbol, bar in ctx.data.session_bars(symbols, session, now).items()}
    run = store.start_run("flatten", day, config_fingerprint=ctx.config.fingerprint(),
                          code_version=code_version())
    sent = execution.submit_exits(lots, kind=execution.FLAT_KIND, reason=FLATTEN_REASON,
                                  broker=ctx.broker, store=store, run_id=run["run_id"],
                                  session=session, now=now, prices=prices)
    for order_id, state, _ in sent:
        if state not in ("rejected", "not_sent"):
            _wait(ctx, order_id, 10.0)
    booked = execution.settle(day, broker=ctx.broker, store=store, official_closes=prices,
                              benchmark_symbol=ctx.config.evaluation.benchmark, now=ctx.now(),
                              only_kinds=execution.INTRADAY_KINDS)
    store.finish_run(run["run_id"], "completed", json.dumps({"orders": len(sent)}))
    for order_id, status, reason in sent:
        print(f"{order_id}: {status}{' (' + reason + ')' if reason else ''}")
    print(f"{len(sent)} flatten order(s) sent, {len(booked.closed)} lot(s) closed, "
          f"{len(store.open_lots())} lot(s) still open. New entries are paused until `resume`.")
    if busy:
        print(f"Skipped {', '.join(busy)}: an order is already working there. Orders sent for "
              "the close cannot be cancelled and will fill at the close; run flatten again "
              "in the next session if a position is left.")
    for item in breaks:
        print(f"Skipped {item.symbol}: the journal holds {item.journal_qty:+d} and the broker "
              f"{item.broker_qty:+d}. Check the account, then use `adopt --symbol {item.symbol}`.")
    _sell_smoke_leftovers(ctx, day, args.timeout)
    failed = [order_id for order_id, status, _ in sent if status in ("rejected", "unknown",
                                                                     "not_sent")]
    failed += [item.symbol for item in breaks]
    store.log_event("warning", "flatten", f"Operator flatten: {len(sent)} order(s) sent, "
                    f"{len(failed)} not accepted.", ts=ctx.now())
    return 1 if failed else 0


# --------------------------------------------------------------------------
# Operator commands on the journal
# --------------------------------------------------------------------------

def status(args: argparse.Namespace, ctx: Context) -> int:
    store, now, today = ctx.store, ctx.now(), ctx.today()
    mode, reason = risk.current_mode(store, today), risk.stored_reason(store)
    print(f"Risk mode: {mode.value}" + (f" ({reason})" if reason and mode is not RiskMode.RUNNING
                                        else ""))
    print("Heartbeat: " + check_heartbeat(store.heartbeat_path, now,
                                          ctx.config.schedule.heartbeat_stale_seconds)[1])
    marks = store.equity_closes()
    print("Last closing equity: " + (f"{marks[-1]['equity']:,.2f} on {marks[-1]['session_date']}"
                                     if marks else "none recorded"))
    positions, online = {}, ctx.broker is not None
    if online:
        try:
            positions = ctx.broker.positions()
            print(f"Account equity now: {ctx.broker.account().equity:,.2f}")
        except BrokerError as exc:
            online = False
            print(f"Broker not reachable ({exc}); showing the journal only.")
    else:
        print("Broker not consulted; showing the journal only.")
    lots, rows, total = store.open_lots(), [], 0.0
    for lot in lots:
        held = positions.get(lot.symbol)
        price = held.current_price if held else None
        pnl = lot.side.sign * lot.qty * (price - lot.entry_price) if price else None
        total += pnl or 0.0
        rows.append((lot.symbol, lot.side.value, lot.qty, lot.sleeve, lot.entry_date,
                     f"{lot.entry_price:.2f}", f"{price:.2f}" if price else "-",
                     f"{pnl:+,.2f}" if pnl is not None else "-"))
    print(f"Open lots: {len(lots)}" + (f", unrealised {total:+,.2f}" if lots and online else ""))
    if rows:
        print(_table(("symbol", "side", "qty", "sleeve", "entered", "entry", "last", "pnl"), rows))
    runs = store.list_runs(since=today)
    print(f"Runs today ({today}): " + (", ".join(f"{row['kind']} {row['status']}" for row in runs)
                                       or "none"))
    orders = store.orders(open_only=True)
    print(f"Open orders: {len(orders)}")
    if orders:
        print(_table(("order", "side", "qty", "type", "status"), [
            (row["client_order_id"], row["side"], row["qty"],
             f"{row['type']}/{row['time_in_force']}", row["status"]) for row in orders]))
    if online:
        try:
            breaks = execution.reconcile_positions(store, ctx.broker, include_unsettled=True)
            foreign = execution.foreign_orders(ctx.broker)
        except BrokerError as exc:
            print(f"Reconciliation: not checked ({exc})")
            return 0
        print("Reconciliation: " + ("; ".join(
            f"{item.symbol} journal {item.journal_qty} broker {item.broker_qty}"
            for item in breaks) or "journal and broker positions agree"))
        if foreign:
            print("Foreign open orders: " + ", ".join(sorted({item.symbol for item in foreign})))
    return 0


def pause(args: argparse.Namespace, ctx: Context) -> int:
    _announce(ctx, risk.pause(ctx.store, args.reason))
    return 0


def resume(args: argparse.Namespace, ctx: Context) -> int:
    equity = ctx.broker.account().equity if args.ack_drawdown else None
    change = risk.resume(ctx.store, today=ctx.today(), ack_drawdown=args.ack_drawdown,
                         equity=equity)
    if change is None:
        print("Already running; nothing changed.")
    else:
        _announce(ctx, change)
    return 0


def kill(args: argparse.Namespace, ctx: Context) -> int:
    _announce(ctx, risk.kill(ctx.store, args.reason))
    print("No order of any kind will be sent, exits included. Orders already at the broker "
          "are not cancelled.")
    return 0


def unkill(args: argparse.Namespace, ctx: Context) -> int:
    _announce(ctx, risk.unkill(ctx.store))
    return 0


def adopt(args: argparse.Namespace, ctx: Context) -> int:
    """Make the journal forget a symbol whose position does not reconcile."""
    store, symbol, now = ctx.store, args.symbol.upper(), ctx.now()
    lots = [lot for lot in store.open_lots() if lot.symbol == symbol]
    journal = sum(lot.side.sign * lot.qty for lot in lots)
    held = ctx.broker.positions().get(symbol)
    broker_qty = held.qty if held else 0
    print(f"{symbol}: journal {journal:+d} in {len(lots)} lot(s), broker {broker_qty:+d}.")
    if journal == broker_qty:
        print("The two agree; nothing to adopt.")
        return 0
    if not lots:
        print("The journal holds no lot in this symbol. The broker position is not the book's; "
              "close it by hand in the Alpaca dashboard. Nothing was changed.")
        return 0
    if args.confirm != CONFIRM_WORD:
        print(f"Nothing was changed. With --confirm {CONFIRM_WORD} the {len(lots)} journal lot(s) "
              f"are closed at the last price with exit reason {ADOPT_REASON}; no order is sent.")
        return 0
    benchmark = ctx.config.evaluation.benchmark
    quotes = ctx.data.latest_quotes([symbol, benchmark])
    price = quotes[symbol].mid if symbol in quotes else (held.current_price if held else None)
    if not price or not price > 0:
        raise Failure(f"no last price for {symbol}; nothing was changed")
    reference = quotes[benchmark].mid if benchmark in quotes else None
    with store.transaction():
        for lot in lots:
            store.close_lot(lot.lot_id, lot.qty, exit_date=ctx.today(), exit_price=float(price),
                            exit_reason=ADOPT_REASON, benchmark_exit_price=reference)
        store.log_event("warning", "operator_adopt",
                        f"Operator adopt: {len(lots)} lot(s) in {symbol} closed in the journal at "
                        f"{price:.2f}; journal was {journal:+d}, broker {broker_qty:+d}.", ts=now)
    print(f"Closed {len(lots)} journal lot(s) in {symbol} at {price:.2f}. No order was sent.")
    if broker_qty:
        print(f"The broker still holds {broker_qty:+d} {symbol}. That position is not the "
              "book's; close it by hand in the Alpaca dashboard.")
    return 0


def alert_test(args: argparse.Namespace, ctx: Context) -> int:
    if isinstance(ctx.notifier, NullNotifier):
        raise Failure("no alert channel is configured; the test alert went to the log only")
    stamp = f"{ctx.now().astimezone(NEW_YORK):%Y-%m-%d %H:%M:%S} New York"
    if not ctx.notifier.send("warning", "Alert test", f"Test alert sent at {stamp}.",
                             key=f"alert-test-{stamp}"):
        raise Failure("the test alert was not delivered; see the log")
    print("Test alert sent on: " + (", ".join(getattr(ctx.notifier, "channel_names", ()))
                                    or "the configured notifier"))
    return 0


# --------------------------------------------------------------------------
# Cycles and the service
# --------------------------------------------------------------------------

def cycle(args: argparse.Namespace, ctx: Context) -> int:
    call = {"run-close": runner.run_close, "run-reconcile": runner.run_reconcile,
            "run-monitor": runner.run_monitor}[args.command]
    extra = {"session_date": args.session_date} if getattr(args, "session_date", None) else {}
    result = call(ctx.now(), **ctx.deps(), **extra)
    print(json.dumps(to_jsonable(result), indent=2, default=str))
    return 1 if result.get("status") in ("failed", "too_late") else 0


def serve(args: argparse.Namespace, ctx: Context) -> int:
    print("Service loop started; stop it with SIGTERM or Ctrl-C.", flush=True)
    runner.serve(**ctx.deps(), clock=ctx.now, sleep=ctx.sleep, stop=ctx.stop)
    print("Service loop stopped. Risk mode and open orders are unchanged.")
    return 0


def report_command(args: argparse.Namespace, ctx: Context) -> int:
    store, config, now = ctx.store, ctx.config, ctx.now()
    if args.kind == "fidelity":
        runs = store.list_runs("close")
        first = date.fromisoformat(runs[0]["session_date"]) if runs else ctx.today()
        if ctx.broker is None:                  # a replay journal, or no credentials
            result = report.fidelity(store, config, [date.fromisoformat(day) for day in
                                                     report.journal_sessions(store)])
            result["markdown"] += ("\n\nThe broker calendar was not consulted: the sessions are "
                                   "those the journal knows of, including the calendar sessions "
                                   "the reconcile runs recorded, so only a session missed "
                                   "after the last reconcile does not show.")
        else:
            settled = timedelta(minutes=config.execution.reconcile_minutes_after_close) + (
                runner.RECONCILE_GIVE_UP)
            days = [item.session_date for item in ctx.broker.calendar(first, ctx.today())
                    if item.close + settled <= now]      # a session still in progress is not missed
            result = report.fidelity(store, config, days)
    elif args.kind == "performance":
        result = report.performance(store, config)
    elif args.kind == "evaluate":
        result = report.evaluate(store, config, ctx.today())
    else:
        result = report.costs(store, config)
    text = report.render(result)
    if args.out:
        Path(args.out).write_text(text.rstrip("\n") + "\n", encoding="utf-8")
        print(f"Report written to {args.out}")
    else:
        print(text)
    return 0


# --------------------------------------------------------------------------
# Research: backtest and replay on public data
# --------------------------------------------------------------------------

def _public_bars(args: argparse.Namespace, config: Config, env: Mapping[str, str]) -> dict:
    symbols = sorted({*config.universe.groups(), config.evaluation.benchmark})
    cache = Path(args.cache_dir) if args.cache_dir else (
        runtime_dir(config, env, _config_path(args, env)) / "cache")
    bars = (load_daily(symbols, cache, refresh=True) if getattr(args, "refresh", False)
            else load_daily(symbols, cache))
    if config.evaluation.benchmark not in bars:
        raise Failure(f"no public data for the benchmark {config.evaluation.benchmark}")
    print(f"Public daily data for {len(bars)} of {len(symbols)} symbols (cache {cache}).",
          file=sys.stderr)
    return bars


def _plain(value: Any) -> Any:
    """JSON-ready copy with undefined figures as null."""
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return to_jsonable(value)


def _measured_costs(config: Config, env: Mapping[str, str], path: str) -> dict[str, float]:
    """The cost model measured from the journal (``report costs``), read only."""
    journal = runtime_dir(config, env, path) / "journal.sqlite3"
    if not journal.exists():
        raise Failure(f"--measured-costs needs a journal; there is none at {journal}")
    with Store(journal.parent) as store:
        return cost_model.cost_model(store, config)


def backtest(args: argparse.Namespace, config: Config, env: Mapping[str, str]) -> int:
    bars = _public_bars(args, config, env)
    costs = (_measured_costs(config, env, _config_path(args, env)) if args.measured_costs
             else None)
    result = run_backtest(config, bars, start=args.start, end=args.end,
                          cost_multiplier=args.cost_multiplier, one_way_costs=costs)
    summary = summarise(result, bars[config.evaluation.benchmark]["close"])
    print(json.dumps(_plain({**summary, "cost_multiplier": args.cost_multiplier,
                             "measured_costs": costs}), indent=2))
    return 0


def edges(args: argparse.Namespace, config: Config, env: Mapping[str, str]) -> int:
    """Back-test every sleeve alone and both books; one results file per edge."""
    bars = _public_bars(args, config, env)
    records = edge_results.simulate(config, bars, start=args.start, end=args.end,
                                    cost_multiplier=args.cost_multiplier)
    paths = edge_results.write(records, args.out)
    print(edge_results.summary_markdown(records))
    print(f"Wrote {len(paths)} files to {Path(args.out).resolve()}.", file=sys.stderr)
    return 0


def research(args: argparse.Namespace, config: Config, env: Mapping[str, str]) -> int:
    """The research loop: rule templates, grid files, budgeted holdout tests."""
    folder = Path(args.dir)
    if args.action == "templates":
        print(research_loop.templates_markdown())
        return 0
    if args.action == "summary":
        print(research_loop.summary_markdown(folder))
        return 0
    if not args.grids:
        raise UsageError(f"research {args.action} needs at least one grid file")
    base = Path(_config_path(args, env)).resolve().parent
    try:
        grids = [research_loop.load_grid(path) for path in args.grids]
        if len({grid.id for grid in grids}) != len(grids):
            raise research_loop.ResearchError("two grid files share an id")
        ledger = research_loop.Ledger(folder / research_loop.LEDGER_FILE)
        if args.action == "check":
            for grid in grids:
                state = "already tested" if ledger.tested(grid.id) else "not tested yet"
                print(f"{grid.id}: {grid.kind}, {len(grid.variants)} variant(s), "
                      f"{len(research_loop.traded_symbols(config, grid, base))} symbols, "
                      f"{state}")
            print(f"Level of the next test: {ledger.next_level():.4f}")
            return 0
        if args.action == "sweep":
            done = [grid.id for grid in grids if ledger.tested(grid.id)]
            if done:
                raise research_loop.ResearchError(
                    f"already in the ledger: {', '.join(done)}. A holdout is tested once; "
                    "a changed idea needs a new id.")
        cache = Path(args.cache_dir) if args.cache_dir else (
            runtime_dir(config, env, _config_path(args, env)) / "cache")
        wanted = sorted({symbol for grid in grids
                         for symbol in research_loop.symbols(config, grid, base)})
        bars = (load_daily(wanted, cache, refresh=True) if args.refresh
                else load_daily(wanted, cache))
        print(f"Public daily data for {len(bars)} of {len(wanted)} symbols (cache {cache}).",
              file=sys.stderr)
        for grid in grids:
            record = research_loop.sweep(config, grid, bars,
                                         ledger if args.action == "sweep" else None, base=base)
            chosen = record["selection"]["selected_params"]
            if args.action == "look":
                print(f"{grid.id}: in-sample only, nothing recorded. Chosen: "
                      f"{research_loop._params(chosen)}")
                for row in record["variants"]:
                    stats = row["in_sample"]
                    print(f"  {research_loop._params(row['params'])}: alpha "
                          f"{research_loop._cell(stats.get('alpha_annual'), '{:.2f}', 100)}% "
                          f"(t {research_loop._cell(stats.get('alpha_t'), '{:.2f}')}), "
                          f"{stats['trades'].get('n', 0)} trades")
                continue
            research_loop.write_record(record, folder)
            test = record["test"]
            print(f"{grid.id}: test {test['index']}, holdout alpha t "
                  f"{research_loop._cell(test['alpha_t'], '{:.2f}')}, p {test['p_value']:.4f} "
                  f"against level {test['level']:.4f}: {test['verdict']}", file=sys.stderr)
    except research_loop.ResearchError as exc:
        raise UsageError(str(exc)) from exc
    if args.action == "sweep":
        research_loop.write_summary(folder)
        print(research_loop.summary_markdown(folder))
    return 0


def replay(args: argparse.Namespace, config: Config, env: Mapping[str, str]) -> int:
    bars = _public_bars(args, config, env)
    folder = Path(args.store_dir) if args.store_dir else (
        runtime_dir(config, env, _config_path(args, env)) / "replay" / f"{args.start}_{args.end}")
    if (folder / "journal.sqlite3").exists():
        raise UsageError(f"{folder} already holds a journal; choose another --store-dir or "
                         "remove it")
    result = runner.replay(config, bars, start=args.start, end=args.end, store_dir=folder)
    print(json.dumps(_plain({
        "sessions": result["sessions"], "statuses": result["statuses"],
        "closed_trades": len(result["trades"]), "open_lots": len(result["open_lots"]),
        "final_equity": result["final_equity"], "journal": result["runtime_dir"]}), indent=2))
    print(f"Reports on this journal: BOOK_RUNTIME_DIR={folder} python -m book report "
          "performance|evaluate|costs|fidelity", file=sys.stderr)
    return 0


# --------------------------------------------------------------------------
# Parser and entry point
# --------------------------------------------------------------------------

def _day(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a date (YYYY-MM-DD): {text}") from exc


def _config_path(args: argparse.Namespace, env: Mapping[str, str]) -> str:
    return args.config or env.get("BOOK_CONFIG") or "config.yaml"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m book", description=(
        "Daily-bar paper-trading book on an Alpaca paper account."))
    parser.add_argument("--config", help="configuration file (default: $BOOK_CONFIG, else "
                        "config.yaml)")
    parser.add_argument("--debug", action="store_true", help="show tracebacks and debug logging")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(name: str, text: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=text, description=text)

    def confirm(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--confirm", default="", metavar=CONFIRM_WORD,
                         help=f"must be the word {CONFIRM_WORD}")

    add("doctor", "Preflight checks; sends no order.")
    sub = add("paper-smoke", "Buy and sell one share on the paper account, or test a "
              "market-on-close order with --cls.")
    confirm(sub)
    sub.add_argument("--symbol", default="SPY")
    sub.add_argument("--cls", action="store_true",
                     help="send a one-share market-on-close buy instead of the round trip")
    sub.add_argument("--timeout", type=float, default=60.0,
                     help="seconds to wait for each fill (default 60)")
    add("serve", "Run the trading service until stopped.")
    add("run-close", "One close run: decide and send today's orders.")
    sub = add("run-reconcile", "One reconcile run: book the session's fills.")
    sub.add_argument("--session-date", type=_day, help="an earlier session to catch up")
    add("run-monitor", "One monitor pass.")
    sub = add("status", "Show risk mode, heartbeat, lots, runs, orders and reconciliation.")
    sub.add_argument("--offline", action="store_true", help="journal only; do not ask the broker")
    add("pause", "Stop new entries; exits continue.").add_argument("--reason", required=True)
    add("resume", "Allow new entries again.").add_argument(
        "--ack-drawdown", action="store_true",
        help="acknowledge a drawdown pause and restart the drawdown measurement")
    add("kill", "Stop every order, exits included.").add_argument("--reason", required=True)
    add("unkill", "Leave the killed state for paused.")
    sub = add("flatten", "Close every journal lot with market orders; pauses entries first.")
    confirm(sub)
    sub.add_argument("--timeout", type=float, default=60.0,
                     help="seconds to wait when selling a leftover smoke share (default 60)")
    sub = add("adopt", "Show an unreconciled symbol; with --confirm, close its journal lots "
              "without trading.")
    sub.add_argument("--symbol", required=True)
    confirm(sub)
    add("alert-test", "Send a test alert on every configured channel.")
    for name, text in (("backtest", "Backtest the configured book on public daily data."),
                       ("edges", "Backtest every sleeve alone; write one results file per edge."),
                       ("replay", "Run the live cycles over history in the simulator.")):
        sub = add(name, text)
        sub.add_argument("--start", type=_day, required=True)
        sub.add_argument("--end", type=_day, required=True)
        sub.add_argument("--cache-dir", help="public data cache (default: "
                         "<runtime>/cache); missing symbols are downloaded")
        if name == "edges":
            sub.add_argument("--cost-multiplier", type=float, default=1.0)
            sub.add_argument("--out", default="edges",
                             help="folder for the results files (default: edges)")
            sub.add_argument("--refresh", action="store_true",
                             help="download every symbol again instead of using the cache")
        elif name == "backtest":
            sub.add_argument("--cost-multiplier", type=float, default=1.0)
            sub.add_argument("--measured-costs", action="store_true",
                             help="use the one-way costs measured from the journal's fills "
                             "(report costs) in place of config.costs")
        else:
            sub.add_argument("--store-dir", help="journal directory of the replay (default: "
                             "<runtime>/replay/<start>_<end>)")
    sub = add("research", "Research loop: test rule variants against a false-discovery budget.")
    sub.add_argument("action", choices=("templates", "check", "look", "sweep", "summary"),
                     help="templates: the rules a grid may use; check: validate grid files; "
                     "look: in-sample only, nothing recorded; sweep: choose in-sample, test the "
                     "holdout once and record it; summary: print the results table")
    sub.add_argument("grids", nargs="*", help="grid files (YAML or JSON)")
    sub.add_argument("--dir", default="research",
                     help="folder of the ledger and the results (default: research)")
    sub.add_argument("--cache-dir", help="public data cache (default: <runtime>/cache); "
                     "missing symbols are downloaded")
    sub.add_argument("--refresh", action="store_true",
                     help="download every symbol again instead of using the cache")
    sub = add("report", "Print a report from the journal.")
    sub.add_argument("kind", choices=("fidelity", "performance", "evaluate", "costs"))
    sub.add_argument("--out", help="write the Markdown to this file instead of printing it")
    return parser


_COMMANDS: dict[str, Callable[[argparse.Namespace, Context], int]] = {
    "paper-smoke": paper_smoke, "flatten": flatten, "serve": serve, "run-close": cycle,
    "run-reconcile": cycle, "run-monitor": cycle, "status": status, "pause": pause,
    "resume": resume, "kill": kill, "unkill": unkill, "adopt": adopt, "alert-test": alert_test,
    "report": report_command,
}


def _offline(args: argparse.Namespace) -> bool:
    """True for the commands that must work without the broker."""
    return (args.command in _JOURNAL_ONLY
            or (args.command == "status" and args.offline)
            or (args.command == "resume" and not args.ack_drawdown)
            or (args.command == "report" and args.kind != "fidelity"))


def _run(args: argparse.Namespace, env: Mapping[str, str], build: Callable[..., Context]) -> int:
    if args.command == "doctor":
        return doctor(args, env, build)
    if args.command in _NEEDS_CONFIRM and args.confirm != CONFIRM_WORD:
        raise UsageError(f"refused: {args.command} places orders on the paper account; repeat it "
                         f"with --confirm {CONFIRM_WORD}")
    config = load_config(_config_path(args, env))
    if args.command == "research":
        return research(args, config, env)
    if args.command in ("backtest", "edges", "replay"):
        if args.end < args.start:
            raise UsageError("--end is before --start")
        return {"backtest": backtest, "edges": edges, "replay": replay}[args.command](
            args, config, env)
    path = _config_path(args, env)
    try:
        ctx = build(config, env, offline=_offline(args), config_path=path)
    except BrokerError as exc:
        if args.command not in ("status", "report") or isinstance(exc, PaperLockError):
            raise
        print(f"Broker not available ({exc}).",
              file=sys.stderr if args.command == "report" else sys.stdout)
        ctx = build(config, env, offline=True, config_path=path)
    try:
        if args.command in _TRADES_BY_HAND:
            with runner.trader_lock(ctx.store.runtime_dir):
                return _COMMANDS[args.command](args, ctx)
        return _COMMANDS[args.command](args, ctx)
    finally:
        ctx.store.close()


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] = os.environ,
         build: Callable[..., Context] = build_context) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:                       # argparse has already printed the usage
        return exc.code if isinstance(exc.code, int) else 2
    logging.basicConfig(
        level=logging.DEBUG if args.debug else (
            logging.INFO if args.command == "serve" else logging.WARNING),
        stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        return _run(args, env, build)
    except Exception as exc:  # noqa: BLE001 - one clear line instead of a traceback
        if args.debug:
            raise
        usage = isinstance(exc, (UsageError, ConfigError, CredentialsError, PaperLockError))
        known = usage or isinstance(exc, (Failure, BrokerError, StoreError, OSError,
                                          risk.RiskError, execution.ExecutionError,
                                          runner.LockBusy))
        text = str(exc) if known else f"{type(exc).__name__}: {exc} (use --debug for details)"
        print(f"error: {text}", file=sys.stderr)
        return 2 if usage else 1
