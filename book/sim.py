"""Deterministic broker and market data over historical daily bars.

``SimWorld`` owns time, prices, the account and the order book; ``SimBroker``
and ``SimMarketData`` are the two views the runner talks to.  Nothing here
uses the network or the wall clock, so tests and replays can run the real
runner over history.

By default the provisional bar of a session shows the day's final high, low
and close.  That is deliberate: a replay then decides on exactly the values
the close-fill backtest uses, and market-on-close orders fill at that same
close, so the two must agree to the cent.  ``set_drift_bps`` moves the
decision price away from the close when a test wants them to differ.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable, Mapping, Sequence

import pandas as pd

from .alpaca import OWN_ORDER_PREFIX, BrokerRejected
from .models import (BAR_COLUMNS, NEW_YORK, AccountSnapshot, BrokerOrder, BrokerPosition, Clock,
                     Group, Instrument, NewsItem, OrderRequest, ProvisionalBar, Quote, SessionDay)


class SimWorld:
    """Shared state of one simulation.  ``bars`` maps symbol to a daily
    DataFrame in the contract format; extra columns after the first five (the
    ``RAW_COLUMNS`` of public research bars) are handed on by ``daily_bars``
    unchanged.  The session calendar is the index of ``calendar_symbol``
    (09:30 to 16:00 New York, 13:00 on ``early_closes``)."""

    def __init__(self, bars: Mapping[str, pd.DataFrame], *, initial_cash: float = 100_000.0,
                 calendar_symbol: str = "SPY", flags: Mapping[str, Instrument] | None = None,
                 early_closes: Iterable[date] = (), moc_cutoff_minutes: int = 10,
                 half_spread_bps: float = 1.0,
                 news: Mapping[str, Sequence[NewsItem]] | None = None) -> None:
        if calendar_symbol not in bars:
            raise ValueError(f"no bars for the calendar symbol {calendar_symbol}")
        for symbol, frame in bars.items():
            if (list(frame.columns[:5]) != list(BAR_COLUMNS)
                    or not isinstance(frame.index, pd.DatetimeIndex)
                    or not frame.index.is_monotonic_increasing):
                raise ValueError(f"{symbol}: bars are not in the contract format")
        self.bars = dict(bars)
        early = set(early_closes)
        self.sessions = [
            SessionDay(day, datetime.combine(day, time(9, 30), NEW_YORK),
                       datetime.combine(day, time(13 if day in early else 16, 0), NEW_YORK))
            for day in (stamp.date() for stamp in bars[calendar_symbol].index)]
        self.flags = dict(flags or {})
        self.news = dict(news or {})
        self.moc_cutoff_minutes = moc_cutoff_minutes
        self.half_spread_bps = half_spread_bps
        self.now = datetime.combine(self.sessions[0].session_date, time(0, 0), NEW_YORK)
        self.cash = float(initial_cash)
        self.positions: dict[str, int] = {}
        self.avg_price: dict[str, float] = {}
        self.orders: dict[str, BrokerOrder] = {}
        self._initial_cash = float(initial_cash)
        self._closed = 0                                   # sessions whose close has passed
        self._close_equity: dict[date, float] = {}
        self._drift: dict[str | None, float] = {}
        self._reject: dict[str, tuple[str, bool]] = {}
        self._partial: dict[str, float] = {}
        self._foreign: set[str] = set()

    # ---------------------------------------------------------------- time

    def set_time(self, now: datetime) -> None:
        """Advance the clock.  Passing a session close fills or expires that
        session's orders at the close and records the closing equity."""
        if now.tzinfo is None:
            raise ValueError("simulated time must be timezone-aware")
        if now < self.now:
            raise ValueError("simulated time cannot go backwards")
        while self._closed < len(self.sessions) and self.sessions[self._closed].close <= now:
            session = self.sessions[self._closed]
            self.now = session.close
            self._settle(session)
            self._closed += 1
            self._close_equity[session.session_date] = self.equity()
        self.now = now

    def current_session(self) -> SessionDay | None:
        """The session that is open right now, if any."""
        if self._closed < len(self.sessions) and self.sessions[self._closed].open <= self.now:
            return self.sessions[self._closed]
        return None

    def session(self, day: date) -> SessionDay | None:
        return next((item for item in self.sessions if item.session_date == day), None)

    # -------------------------------------------------------------- prices

    def set_drift_bps(self, bps: float, symbol: str | None = None) -> None:
        """Make the intraday reference price differ from the day's close by
        ``bps`` (for one symbol, or for all when ``symbol`` is None)."""
        self._drift[symbol] = float(bps)

    def _row(self, symbol: str, day: date) -> Any:
        frame = self.bars.get(symbol)
        stamp = pd.Timestamp(day)
        return frame.loc[stamp] if frame is not None and stamp in frame.index else None

    def provisional(self, symbol: str, session: SessionDay,
                    asof: datetime) -> ProvisionalBar | None:
        """The session's bar for ``symbol`` as the simulator shows it intraday."""
        row = self._row(symbol, session.session_date)
        if row is None:
            return None
        drift = self._drift.get(symbol, self._drift.get(None, 0.0))
        last = float(row["close"]) * (1 + drift / 1e4)
        half = last * self.half_spread_bps / 1e4
        return ProvisionalBar(symbol=symbol, session_date=session.session_date,
                              open=float(row["open"]), high=max(float(row["high"]), last),
                              low=min(float(row["low"]), last), last=last,
                              volume=float(row["volume"]), asof=asof, bid=last - half,
                              ask=last + half, source="sim")

    def price(self, symbol: str) -> float | None:
        """Current mark: the reference price while a session is open, else
        the latest completed close."""
        session = self.current_session()
        bar = self.provisional(symbol, session, self.now) if session else None
        if bar is not None:
            return bar.last
        frame = self.bars.get(symbol)
        if frame is None or not self._closed:
            return None
        cutoff = pd.Timestamp(self.sessions[self._closed - 1].session_date)
        count = frame.index.searchsorted(cutoff, side="right")
        return float(frame["close"].iloc[count - 1]) if count else None

    # ------------------------------------------------------------- account

    def equity(self) -> float:
        return self.cash + sum(qty * (self.price(symbol) or self.avg_price[symbol])
                               for symbol, qty in self.positions.items())

    def last_equity(self) -> float:
        """Equity at the close of the latest session before today."""
        earlier = [value for day, value in self._close_equity.items() if day < self.now.date()]
        return earlier[-1] if earlier else self._initial_cash

    def _fill(self, order: BrokerOrder, qty: int, price: float, status: str) -> None:
        signed = qty if order.side == "buy" else -qty
        held = self.positions.get(order.symbol, 0)
        after = held + signed
        self.cash -= signed * price
        if after == 0:
            self.positions.pop(order.symbol, None)
            self.avg_price.pop(order.symbol, None)
        elif qty:
            if held == 0 or (held > 0) != (after > 0):
                self.avg_price[order.symbol] = price
            elif (held > 0) == (signed > 0):               # adding: average the cost in
                self.avg_price[order.symbol] = (
                    abs(held) * self.avg_price[order.symbol] + qty * price) / abs(after)
            self.positions[order.symbol] = after
        self.orders[order.client_order_id] = replace(
            order, status=status, filled_qty=order.filled_qty + qty,
            filled_avg_price=price if qty else order.filled_avg_price,
            filled_at=self.now if qty else order.filled_at)

    def _take(self, order: BrokerOrder, price: float) -> None:
        """Fill an order in full, or the armed fraction of it."""
        fraction = self._partial.pop(order.symbol, None)
        if fraction is None:
            self._fill(order, order.qty, price, "filled")
        else:
            self._fill(order, int(order.qty * fraction), price, "partially_filled")

    def _settle(self, session: SessionDay) -> None:
        """Resolve every working order at the session close."""
        for order in [item for item in self.orders.values() if item.is_open]:
            final = "expired"
            row = self._row(order.symbol, session.session_date)
            armed = self._reject.get(order.symbol)
            if order.client_order_id in self._foreign or order.status == "partially_filled":
                pass                                       # the unfilled part just lapses
            elif armed is not None and armed[1]:
                del self._reject[order.symbol]
                order, final = replace(order, reject_reason=armed[0]), "rejected"
            elif row is None:
                final = "canceled"                         # no print in the symbol today
            else:
                close = float(row["close"])
                if order.type == "market" or (close <= order.limit_price if order.side == "buy"
                                              else close >= order.limit_price):
                    self._take(order, close)
                    order = self.orders[order.client_order_id]
            if order.is_open:
                self.orders[order.client_order_id] = replace(order, status=final)

    # --------------------------------------------------------------- hooks

    def reject_next(self, symbol: str, reason: str = "rejected by the simulator", *,
                    at_close: bool = False) -> None:
        """Refuse the next order in ``symbol``: at submission by default, or
        after acceptance (status "rejected" at the close) with ``at_close``."""
        self._reject[symbol] = (reason, at_close)

    def partial_fill_next(self, symbol: str, fraction: float) -> None:
        """Fill only ``fraction`` of the next order that fills in ``symbol``;
        the rest expires at the close."""
        self._partial[symbol] = fraction

    def inject_position(self, symbol: str, qty: int) -> None:
        """Set the broker position directly, as a trade outside the book made
        at the current mark would (equity does not jump)."""
        price = self.price(symbol)
        if price is None:
            raise ValueError(f"no price for {symbol} at {self.now}")
        self.cash -= (qty - self.positions.get(symbol, 0)) * price
        self.positions.pop(symbol, None)
        self.avg_price.pop(symbol, None)
        if qty:
            self.positions[symbol], self.avg_price[symbol] = qty, price

    def inject_foreign_order(self, symbol: str, side: str, qty: int, *,
                             client_order_id: str = "manual-1",
                             limit_price: float | None = None) -> BrokerOrder:
        """Place a working order that is not the book's.  It never fills and
        lapses at the next close."""
        order = BrokerOrder(client_order_id=client_order_id,
                            broker_order_id=f"sim-{len(self.orders) + 1}", symbol=symbol,
                            side=side, qty=qty, type="limit" if limit_price else "market",
                            time_in_force="day", status="new", limit_price=limit_price,
                            submitted_at=self.now)
        self.orders[client_order_id] = order
        self._foreign.add(client_order_id)
        return order


class SimBroker:
    """``book.interfaces.Broker`` on a ``SimWorld``."""

    def __init__(self, world: SimWorld) -> None:
        self.world = world

    def is_paper(self) -> bool:
        return True

    def clock(self) -> Clock:
        world = self.world
        after = max(world.sessions[-1].session_date, world.now.date()) + timedelta(days=1)
        while after.weekday() >= 5:
            after += timedelta(days=1)
        ahead = world.sessions[world._closed:] + [SessionDay(
            after, datetime.combine(after, time(9, 30), NEW_YORK),
            datetime.combine(after, time(16, 0), NEW_YORK))]
        is_open = world.current_session() is not None
        return Clock(now=world.now, is_open=is_open, next_open=ahead[1 if is_open else 0].open,
                     next_close=ahead[0].close)

    def calendar(self, start: date, end: date) -> list[SessionDay]:
        return [item for item in self.world.sessions if start <= item.session_date <= end]

    def account(self) -> AccountSnapshot:
        """Buying power is a plain 2x margin model: twice equity less the
        gross value of open positions."""
        world = self.world
        equity = world.equity()
        gross = sum(abs(item.market_value) for item in self.positions().values())
        return AccountSnapshot(equity=equity, cash=world.cash,
                               buying_power=max(0.0, 2 * equity - gross),
                               last_equity=world.last_equity(), account_id_hash="sim")

    def positions(self) -> dict[str, BrokerPosition]:
        world, out = self.world, {}
        for symbol, qty in sorted(world.positions.items()):
            price = world.price(symbol) or world.avg_price[symbol]
            out[symbol] = BrokerPosition(symbol, qty, world.avg_price[symbol], qty * price, price)
        return out

    def asset_flags(self, symbols: Sequence[str]) -> dict[str, Instrument]:
        """Flags given to the world, else everything with bars is tradable,
        shortable and easy to borrow."""
        known = self.world.bars
        return {symbol: self.world.flags.get(symbol) or Instrument(
            symbol, Group.STOCK, tradable=symbol in known, shortable=symbol in known,
            easy_to_borrow=symbol in known) for symbol in symbols}

    def _refusal(self, request: OrderRequest) -> str | None:
        world, symbol = self.world, request.symbol
        armed = world._reject.get(symbol)
        if armed is not None and not armed[1]:
            del world._reject[symbol]
            return armed[0]
        flags = self.asset_flags([symbol])[symbol]
        if symbol not in world.bars:
            return f"asset {symbol} not found"
        if not flags.tradable:
            return f"asset {symbol} is not tradable"
        session = world.current_session()
        if session is None:
            return "market is closed"
        cutoff = session.close - timedelta(minutes=world.moc_cutoff_minutes)
        if request.time_in_force == "cls" and world.now >= cutoff:
            return "cls orders are not accepted after the cutoff"
        if request.side == "sell":
            held = world.positions.get(symbol, 0)
            resting = sum(item.qty - item.filled_qty for item in world.orders.values()
                          if item.is_open and item.symbol == symbol and item.side == "sell")
            if held > 0 and request.qty > held - resting:
                return "insufficient qty available for order"     # no flip through zero
            if held <= 0 and not flags.shortable:
                return f"asset {symbol} cannot be sold short"
        return None

    def submit(self, request: OrderRequest) -> BrokerOrder:
        """Accept or refuse an order (``BrokerRejected``).  Market day orders
        fill at once at the quote; everything else waits for the close."""
        world = self.world
        if request.client_order_id in world.orders:
            return world.orders[request.client_order_id]
        reason = self._refusal(request)
        if reason:
            raise BrokerRejected(reason)
        order = BrokerOrder(client_order_id=request.client_order_id,
                            broker_order_id=f"sim-{len(world.orders) + 1}", symbol=request.symbol,
                            side=request.side, qty=request.qty, type=request.type,
                            time_in_force=request.time_in_force, status="accepted",
                            limit_price=request.limit_price, submitted_at=world.now)
        world.orders[order.client_order_id] = order
        bar = world.provisional(request.symbol, world.current_session(), world.now)
        if request.type == "market" and request.time_in_force == "day" and bar is not None:
            world._take(order, bar.ask if request.side == "buy" else bar.bid)
        return world.orders[order.client_order_id]

    def get_order(self, client_order_id: str) -> BrokerOrder | None:
        return self.world.orders.get(client_order_id)

    def open_orders(self) -> list[BrokerOrder]:
        return [item for item in self.world.orders.values() if item.is_open]

    def cancel(self, client_order_id: str) -> None:
        """Cancel one of the book's own working orders; foreign orders are
        refused, finished or unknown orders are a no-op."""
        if not client_order_id.startswith(OWN_ORDER_PREFIX):
            raise ValueError(f"{client_order_id} is not a book order; foreign orders are never "
                             "cancelled")
        order = self.world.orders.get(client_order_id)
        if order is not None and order.is_open:
            self.world.orders[client_order_id] = replace(order, status="canceled")


class SimMarketData:
    """``book.interfaces.MarketData`` on a ``SimWorld``; it never shows
    anything later than the world's current time."""

    def __init__(self, world: SimWorld) -> None:
        self.world = world

    def daily_bars(self, symbols: Sequence[str], start: date, end: date) -> dict[str, Any]:
        world, out = self.world, {}
        if not world._closed:
            return out
        last = min(pd.Timestamp(end), pd.Timestamp(world.sessions[world._closed - 1].session_date))
        for symbol in symbols:
            frame = world.bars.get(symbol)
            part = None if frame is None else frame.loc[pd.Timestamp(start):last]
            if part is not None and len(part):
                out[symbol] = part.copy()
        return out

    def session_bars(self, symbols: Sequence[str], session: SessionDay,
                     asof: datetime) -> dict[str, ProvisionalBar]:
        if min(asof, self.world.now) < session.open:
            return {}
        bars = (self.world.provisional(symbol, session, asof) for symbol in symbols)
        return {bar.symbol: bar for bar in bars if bar is not None}

    def latest_quotes(self, symbols: Sequence[str]) -> dict[str, Quote]:
        world, out = self.world, {}
        for symbol in symbols:
            price = world.price(symbol)
            if price is not None:
                half = price * world.half_spread_bps / 1e4
                out[symbol] = Quote(symbol, price - half, price + half, world.now)
        return out

    def news(self, symbols: Sequence[str], start: datetime, end: datetime,
             limit_per_symbol: int = 5) -> dict[str, list[NewsItem]]:
        out: dict[str, list[NewsItem]] = {}
        for symbol in symbols:
            items = sorted((item for item in self.world.news.get(symbol, ())
                            if start <= item.created_at <= min(end, self.world.now)),
                           key=lambda item: item.created_at, reverse=True)
            if items:
                out[symbol] = items[:limit_per_symbol]
        return out
