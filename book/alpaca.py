"""Alpaca adapter: the only module that touches alpaca-py.

Paper only.  The trading client is always built with ``paper=True``, every
broker call re-checks that its base URL is the paper host, and there is no
argument, environment variable or code path that selects the live endpoint.

Reads retry transient failures with a bounded backoff.  Writes are sent once:
when a submission fails ambiguously the order is looked up by its
deterministic client order id instead of being sent again.  (alpaca-py itself
re-sends any request on HTTP 429 and 504; the client order id makes that safe,
because Alpaca refuses a second order with the same id.)

SDK clients are built lazily and can be injected, so tests use fakes with the
same method names and never reach the network.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import math
import os
import time as time_module
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse

import pandas as pd

from .config import Config
from .models import (BAR_COLUMNS, NEW_YORK, UTC, AccountSnapshot, BrokerOrder, BrokerPosition,
                     Clock, Group, Instrument, NewsItem, OrderRequest, ProvisionalBar, Quote,
                     SessionDay)

log = logging.getLogger(__name__)

PAPER_HOST = "paper-api.alpaca.markets"
OWN_ORDER_PREFIX = "bk-"
_TRANSIENT_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_READ_ATTEMPTS = 3
_HTTP_TIMEOUT = (5.0, 30.0)            # connect, read; alpaca-py sets none of its own
_MIN_SECONDS_TO_CLOSE = 30
_CHUNK = 100
_TRUTHY = frozenset({"1", "true", "yes", "on"})


class BrokerError(RuntimeError):
    """Any failure reported by or about Alpaca.  ``status`` is the HTTP status
    when there was one."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class BrokerUnavailable(BrokerError):
    """Alpaca could not be reached, or the outcome of a request is unknown."""


class BrokerRejected(BrokerError):
    """A definitive refusal of an order; nothing is working at the broker."""

    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(reason, status)
        self.reason = reason


class NotSent(BrokerError):
    """``submit`` stopped before it posted anything.  The client id is still
    clean: nothing under it can reach the broker from this attempt."""


class PaperLockError(BrokerError):
    """Something tried to point the adapter away from the paper endpoint."""


class CredentialsError(BrokerError):
    """API credentials are missing or unreadable."""


class FractionalPositionError(BrokerError):
    """The account holds a fractional position, which a whole-share book
    cannot reconcile."""


class _Credentials:
    """Key pair holder whose repr never shows the values."""

    __slots__ = ("key", "secret")

    def __init__(self, key: str, secret: str) -> None:
        self.key, self.secret = key, secret

    def __repr__(self) -> str:
        return "<alpaca credentials>"


def _unreadable(variable: str) -> str:
    """The message for a secret file this process may not read.  Docker
    Compose mounts a file secret with the host file's owner and mode, so the
    container's user (uid 10001) needs read access on the host file."""
    return (f"cannot read {variable}: permission denied for user id {os.getuid()}. Give that "
            "user read access to the host file, for example `sudo chgrp 10001 <file>` and "
            "`chmod 640 <file>` (README, Getting started, step 1)")


def load_credentials(env: Mapping[str, str] = os.environ) -> tuple[str, str]:
    """Return (key, secret) from ``ALPACA_API_KEY`` / ``ALPACA_SECRET_KEY`` or
    from the dotenv-style file named by ``ALPACA_SECRETS_FILE``.  The values
    are never logged and never appear in an error message."""
    found = {name: (env.get(name) or "").strip()
             for name in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY")}
    path = (env.get("ALPACA_SECRETS_FILE") or "").strip()
    if path and not all(found.values()):
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except PermissionError as exc:
            raise CredentialsError(_unreadable("ALPACA_SECRETS_FILE")) from exc
        except OSError as exc:
            raise CredentialsError("cannot read ALPACA_SECRETS_FILE") from exc
        for line in lines:
            name, sep, value = line.strip().removeprefix("export ").partition("=")
            if sep and name.strip() in found and not found[name.strip()]:
                found[name.strip()] = value.strip().strip("'\"")
    if not all(found.values()):
        raise CredentialsError("set ALPACA_API_KEY and ALPACA_SECRET_KEY, or ALPACA_SECRETS_FILE")
    return found["ALPACA_API_KEY"], found["ALPACA_SECRET_KEY"]


def _require_paper(config: Config, env: Mapping[str, str]) -> None:
    if config.mode != "paper":
        raise PaperLockError("config.mode must be 'paper'; this build has no live-trading path")
    flag = env.get("ALPACA_PAPER")
    if flag is not None and flag.strip().lower() not in _TRUTHY:
        raise PaperLockError("ALPACA_PAPER must be absent or truthy; this build is paper only")


def _host(client: Any) -> str:
    base = getattr(client, "_base_url", "")
    return urlparse(str(getattr(base, "value", base))).hostname or ""


def _with_timeout(client: Any) -> Any:
    """Give the SDK's HTTP session a timeout, so a hung connection cannot
    stall the close run past the order cutoff."""
    session = getattr(client, "_session", None)
    if session is not None:
        session.request = functools.partial(session.request, timeout=_HTTP_TIMEOUT)
    return client


def _status(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def _message(exc: BaseException) -> str:
    """The broker's own explanation when there is one, else the error text."""
    try:
        text = str(exc.message)                # APIError parses its JSON body lazily
    except Exception:  # noqa: BLE001 - not an API error, or a body that is not JSON
        text = str(exc)
    return (text or type(exc).__name__)[:300]


def _is_transient(exc: BaseException) -> bool:
    """Timeouts, dropped connections, rate limiting and server-side errors."""
    from requests.exceptions import ConnectionError as HttpConnectionError, Timeout
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        status = _status(current)
        if status is not None:
            return status in _TRANSIENT_STATUS
        if isinstance(current, (TimeoutError, ConnectionError, HttpConnectionError, Timeout)):
            return True
        current = current.__cause__
    return False


def _read(what: str, call: Callable[[], Any], sleep: Callable[[float], None]) -> Any:
    """Run a read, retrying transient failures.  Exhausted retries raise
    ``BrokerUnavailable``; any other HTTP error raises ``BrokerError``."""
    delay = 0.5
    for attempt in range(1, _READ_ATTEMPTS + 1):
        try:
            return call()
        except Exception as exc:  # noqa: BLE001 - classified below
            if not _is_transient(exc):
                if _status(exc) is None:
                    raise
                raise BrokerError(f"{what} failed: {_message(exc)}", _status(exc)) from exc
            if attempt == _READ_ATTEMPTS:
                raise BrokerUnavailable(f"{what} failed after {attempt} attempts: "
                                        f"{_message(exc)}", _status(exc)) from exc
            log.warning("%s failed (%s); retry %d of %d", what, type(exc).__name__, attempt,
                        _READ_ATTEMPTS - 1)
            sleep(delay)
            delay *= 2


def _text(value: Any) -> str:
    return str(getattr(value, "value", value) or "").lower()


def _number(value: Any, what: str) -> float:
    try:
        result = float(Decimal(str(value)))
    except (InvalidOperation, ValueError) as exc:
        raise BrokerError(f"{what} is not a number") from exc
    if not math.isfinite(result):
        raise BrokerError(f"{what} is not finite")
    return result


def _optional(value: Any, what: str) -> float | None:
    return None if value is None else _number(value, what)


def _new_york(value: datetime) -> datetime:
    """Calendar times arrive naive and mean New York wall time."""
    return value.replace(tzinfo=NEW_YORK) if value.tzinfo is None else value.astimezone(NEW_YORK)


def _order(raw: Any) -> BrokerOrder:
    client_id = str(raw.client_order_id)

    def shares(value: Any, what: str) -> int:
        amount = 0.0 if value is None else _number(value, f"order {client_id} {what}")
        if amount != int(amount) and client_id.startswith(OWN_ORDER_PREFIX):
            raise BrokerError(f"order {client_id} has a fractional {what} ({amount})")
        return math.ceil(amount)       # foreign fractional orders still block their symbol

    return BrokerOrder(
        client_order_id=client_id, broker_order_id=str(raw.id), symbol=str(raw.symbol or ""),
        side="buy" if _text(raw.side).startswith("buy") else "sell", qty=shares(raw.qty, "qty"),
        type=_text(raw.type or getattr(raw, "order_type", None)),
        time_in_force=_text(raw.time_in_force), status=_text(raw.status),
        filled_qty=shares(raw.filled_qty, "filled_qty"),
        filled_avg_price=_optional(raw.filled_avg_price, "filled_avg_price"),
        limit_price=_optional(raw.limit_price, "limit_price"),
        submitted_at=raw.submitted_at, filled_at=raw.filled_at)


class AlpacaBroker:
    """``book.interfaces.Broker`` on an Alpaca paper account."""

    def __init__(self, config: Config, *, credentials: tuple[str, str] | None = None,
                 trading_client: Any = None, env: Mapping[str, str] = os.environ,
                 sleep: Callable[[float], None] = time_module.sleep) -> None:
        _require_paper(config, env)
        if trading_client is not None and _host(trading_client) != PAPER_HOST:
            raise PaperLockError("the supplied trading client does not point at the paper API")
        self._credentials = _Credentials(*credentials) if credentials else None
        self._trading = trading_client
        self._sleep = sleep

    def __repr__(self) -> str:
        return "AlpacaBroker(paper)"

    def _client(self) -> Any:
        if self._trading is None:
            if self._credentials is None:
                raise CredentialsError("AlpacaBroker was built without credentials")
            from alpaca.trading.client import TradingClient
            self._trading = _with_timeout(TradingClient(
                self._credentials.key, self._credentials.secret, paper=True))
        if _host(self._trading) != PAPER_HOST:
            raise PaperLockError("the trading client does not point at the paper API")
        return self._trading

    def _get(self, what: str, call: Callable[[Any], Any]) -> Any:
        client = self._client()
        return _read(what, lambda: call(client), self._sleep)

    def is_paper(self) -> bool:
        """True only when the client's base URL host is the paper API."""
        try:
            self._client()
        except PaperLockError:
            return False
        return True

    def clock(self) -> Clock:
        raw = self._get("clock", lambda client: client.get_clock())
        return Clock(now=_new_york(raw.timestamp), is_open=bool(raw.is_open),
                     next_open=_new_york(raw.next_open), next_close=_new_york(raw.next_close))

    def calendar(self, start: date, end: date) -> list[SessionDay]:
        from alpaca.trading.requests import GetCalendarRequest
        request = GetCalendarRequest(start=start, end=end)
        days = self._get("calendar", lambda client: client.get_calendar(request))
        return [SessionDay(day.date, _new_york(day.open), _new_york(day.close)) for day in days]

    def account(self) -> AccountSnapshot:
        """Account snapshot.  ``buying_power`` is the Reg T (overnight) figure
        when Alpaca reports one, because every position here is held overnight
        and the plain figure can include 4x intraday leverage."""
        raw = self._get("account", lambda client: client.get_account())
        power = getattr(raw, "regt_buying_power", None)
        blocked = any(getattr(raw, name, False) for name in
                      ("trading_blocked", "account_blocked", "trade_suspended_by_user"))
        return AccountSnapshot(
            equity=_number(raw.equity, "equity"), cash=_number(raw.cash, "cash"),
            buying_power=_number(raw.buying_power if power is None else power, "buying_power"),
            last_equity=_number(raw.last_equity, "last_equity"),
            shorting_enabled=bool(raw.shorting_enabled), trading_blocked=blocked,
            account_id_hash=hashlib.sha256(str(raw.account_number).encode()).hexdigest()[:12])

    def positions(self) -> dict[str, BrokerPosition]:
        """Signed whole-share positions.  A fractional position raises
        ``FractionalPositionError``: the book cannot reconcile it."""
        out: dict[str, BrokerPosition] = {}
        for raw in self._get("positions", lambda client: client.get_all_positions()):
            symbol = str(raw.symbol)
            amount = abs(_number(raw.qty, f"{symbol} position qty"))
            if amount != int(amount):
                raise FractionalPositionError(
                    f"{symbol}: fractional position of {amount} shares cannot be reconciled")
            qty = int(amount) * (-1 if _text(raw.side) == "short" else 1)
            price = _optional(raw.current_price, f"{symbol} current_price")
            value = _optional(raw.market_value, f"{symbol} market_value")
            out[symbol] = BrokerPosition(
                symbol=symbol, qty=qty,
                avg_entry_price=_number(raw.avg_entry_price, f"{symbol} avg_entry_price"),
                market_value=qty * (price or 0.0) if value is None else value,
                current_price=price or 0.0)
        return out

    def asset_flags(self, symbols: Sequence[str]) -> dict[str, Instrument]:
        """Tradable, shortable and easy-to-borrow flags, one asset lookup per
        symbol (the bulk listing can fail SDK validation on a single unknown
        exchange).  An unknown symbol comes back as not tradable."""
        out: dict[str, Instrument] = {}
        for symbol in dict.fromkeys(symbols):
            try:
                raw = self._get(f"asset {symbol}", lambda client, s=symbol: client.get_asset(s))
            except BrokerError as exc:
                if exc.status != 404:
                    raise
                out[symbol] = Instrument(symbol, Group.STOCK, tradable=False)
                continue
            out[symbol] = Instrument(
                symbol, Group.STOCK,
                tradable=bool(raw.tradable) and _text(raw.status) == "active",
                shortable=bool(raw.shortable),
                easy_to_borrow=_text(getattr(raw, "borrow_status", None)) == "easy_to_borrow")
        return out

    def submit(self, request: OrderRequest) -> BrokerOrder:
        """Send one order, at most once.  Returns the broker's order, including
        an order that already exists under the same client id.  Raises
        ``BrokerRejected`` when nothing is working at the broker and
        ``BrokerUnavailable`` when the outcome could not be established (call
        again later; the client id keeps that safe).  An order accepted here
        can still be rejected by the exchange afterwards: check its status.

        Nothing is sent while Alpaca's clock says the market is closed or
        within its last seconds, because Alpaca would queue the order for the
        next session.  Limit prices are rounded to the tick Alpaca accepts.
        ``NotSent`` when that clock cannot be read: no order was posted."""
        try:
            clock = self.clock()
        except PaperLockError:
            raise
        except BrokerError as exc:
            raise NotSent(f"not sent: the broker clock could not be read ({exc})",
                          exc.status) from exc
        to_close = (clock.next_close - clock.now).total_seconds()
        if not clock.is_open or to_close < _MIN_SECONDS_TO_CLOSE:
            existing = self.get_order(request.client_order_id)
            if existing is not None:
                return existing
            raise BrokerRejected("not sent: the market is closed or about to close")
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest
        common = dict(symbol=request.symbol, qty=request.qty, side=OrderSide(request.side),
                      time_in_force=TimeInForce(request.time_in_force),
                      client_order_id=request.client_order_id)
        if request.type == "limit":
            tick = 2 if request.limit_price >= 1 else 4
            order = LimitOrderRequest(limit_price=round(request.limit_price, tick), **common)
        else:
            order = MarketOrderRequest(**common)
        client = self._client()
        try:
            return _order(client.submit_order(order))
        except Exception as exc:  # noqa: BLE001 - classified below
            status, message = _status(exc), _message(exc)
            duplicate = "client_order_id must be unique" in message.lower()
            if (status is not None and 400 <= status < 500 and status not in _TRANSIENT_STATUS
                    and not duplicate):
                raise BrokerRejected(message, status) from exc
            # The order may exist: look it up instead of sending it again.
            log.warning("submit %s: outcome unclear (%s); looking the order up",
                        request.client_order_id, type(exc).__name__)
            existing = self.get_order(request.client_order_id)
            if existing is None:
                raise BrokerUnavailable(f"submit {request.client_order_id}: outcome unknown and "
                                        f"no such order at the broker yet ({message})",
                                        status) from exc
            return existing

    def get_order(self, client_order_id: str) -> BrokerOrder | None:
        try:
            return _order(self._get(f"order {client_order_id}", lambda client:
                                    client.get_order_by_client_id(client_order_id)))
        except BrokerError as exc:
            if exc.status == 404:
                return None
            raise

    def open_orders(self) -> list[BrokerOrder]:
        """Every working order in the account, foreign ones included."""
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest
        request = GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500)
        return [_order(raw) for raw in
                self._get("open orders", lambda client: client.get_orders(request))]

    def cancel(self, client_order_id: str) -> None:
        """Request cancellation of one of the book's own working orders.  A
        missing or finished order is a no-op.  Foreign orders are refused.
        Alpaca only acknowledges the request; poll ``get_order`` to confirm."""
        if not client_order_id.startswith(OWN_ORDER_PREFIX):
            raise ValueError(f"{client_order_id} is not a book order; foreign orders are never "
                             "cancelled")
        order = self.get_order(client_order_id)
        if order is None or order.is_terminal:
            return
        client = self._client()
        try:
            client.cancel_order_by_id(order.broker_order_id)
        except Exception as exc:  # noqa: BLE001 - classified below
            if _status(exc) in (404, 422):         # gone, or no longer cancellable
                return
            kind = BrokerUnavailable if _is_transient(exc) else BrokerError
            raise kind(f"cancel {client_order_id} failed: {_message(exc)}", _status(exc)) from exc


class AlpacaMarketData:
    """``book.interfaces.MarketData`` on Alpaca's data API.

    ``calendar`` (normally ``AlpacaBroker.calendar``) tells ``daily_bars`` when
    today's session closes; without it a 16:00 New York close is assumed.
    ``now`` supplies the wall clock.  ``last_history_feed`` names the feed that
    served the most recent history request, so a fall-back from SIP to IEX
    (whose volumes are a small fraction of the consolidated tape) is visible."""

    def __init__(self, config: Config, *, credentials: tuple[str, str] | None = None,
                 data_client: Any = None, news_client: Any = None,
                 calendar: Callable[[date, date], list[SessionDay]] | None = None,
                 now: Callable[[], datetime] | None = None,
                 sleep: Callable[[float], None] = time_module.sleep) -> None:
        self._data_config = config.data
        self._credentials = _Credentials(*credentials) if credentials else None
        self._data, self._news = data_client, news_client
        self._calendar = calendar
        self._now = now or (lambda: datetime.now(UTC))
        self._sleep = sleep
        self.last_history_feed = config.data.history_feed

    def __repr__(self) -> str:
        return "AlpacaMarketData()"

    def _keys(self) -> _Credentials:
        if self._credentials is None:
            raise CredentialsError("AlpacaMarketData was built without credentials")
        return self._credentials

    def _data_client(self) -> Any:
        if self._data is None:
            from alpaca.data.historical import StockHistoricalDataClient
            self._data = _with_timeout(StockHistoricalDataClient(self._keys().key,
                                                                 self._keys().secret))
        return self._data

    def _bars(self, symbols: Sequence[str], timeframe: Any, start: datetime, end: datetime,
              feed: str, adjustment: Any) -> dict[str, list[Any]]:
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockBarsRequest
        client, out = self._data_client(), {}
        wanted = list(dict.fromkeys(symbols))
        for index in range(0, len(wanted), _CHUNK):
            request = StockBarsRequest(symbol_or_symbols=wanted[index:index + _CHUNK],
                                       timeframe=timeframe, start=start, end=end,
                                       adjustment=adjustment, feed=DataFeed(feed))
            out.update(_read(f"{feed} bars", lambda: client.get_stock_bars(request),
                             self._sleep).data)
        return out

    def _history(self, symbols: Sequence[str], timeframe: Any, start: datetime, end: datetime,
                 adjustment: Any) -> dict[str, list[Any]]:
        """Bars from the history feed.  A SIP request ends at least
        ``delayed_minutes`` ago, which is what the free plan allows; if the
        plan still refuses SIP, the live feed serves the request instead."""
        cfg = self._data_config
        self.last_history_feed = cfg.history_feed
        capped = min(end, self._now() - timedelta(minutes=cfg.delayed_minutes)) \
            if cfg.history_feed == "sip" else end
        if capped <= start:
            return {}
        try:
            return self._bars(symbols, timeframe, start, capped, cfg.history_feed, adjustment)
        except BrokerError as exc:
            refused = "subscription does not permit" in str(exc).lower()
            if not refused or cfg.feed == cfg.history_feed:
                raise
            log.warning("the data plan refused %s history; using %s instead", cfg.history_feed,
                        cfg.feed)
            self.last_history_feed = cfg.feed
            return self._bars(symbols, timeframe, start, end, cfg.feed, adjustment)

    def _last_complete_session(self) -> date:
        """The latest date whose daily bar can be final.  Today counts once
        the session has closed and, on the delayed SIP feed, the delay has
        passed too (before that the feed cannot hold the closing auction)."""
        now = self._now().astimezone(NEW_YORK)
        today = now.date()
        close = datetime.combine(today, time(16, 0), NEW_YORK)
        if self._calendar is not None:
            try:
                days = self._calendar(today, today)
                close = days[0].close if days and days[0].session_date == today else None
            except BrokerError:
                log.warning("calendar unavailable; assuming a 16:00 New York close")
        if close is not None and self.last_history_feed == "sip":
            close += timedelta(minutes=self._data_config.delayed_minutes)
        return today if close is not None and now >= close else today - timedelta(days=1)

    def daily_bars(self, symbols: Sequence[str], start: date, end: date) -> dict[str, Any]:
        """Completed sessions in [start, end], adjusted for splits and
        dividends, in the contract's DataFrame format."""
        from alpaca.data.enums import Adjustment
        from alpaca.data.timeframe import TimeFrame
        raw = self._history(symbols, TimeFrame.Day, datetime.combine(start, time.min, NEW_YORK),
                            datetime.combine(end, time.max, NEW_YORK), Adjustment.ALL)
        last = min(end, self._last_complete_session())
        out: dict[str, Any] = {}
        for symbol, bars in raw.items():
            rows = {}
            for bar in bars:
                day = _aware(bar.timestamp).astimezone(NEW_YORK).date()
                if start <= day <= last:
                    rows[pd.Timestamp(day)] = [float(getattr(bar, name)) for name in BAR_COLUMNS]
            if rows:
                out[symbol] = pd.DataFrame.from_dict(rows, orient="index", dtype=float,
                                                     columns=list(BAR_COLUMNS)).sort_index()
        return out

    def session_bars(self, symbols: Sequence[str], session: SessionDay,
                     asof: datetime) -> dict[str, ProvisionalBar]:
        """Today's provisional bar per symbol from unadjusted 1-minute bars:
        history-feed minutes up to ``asof`` minus the feed delay, live-feed
        minutes after that.  ``last`` is the quote midpoint when the quote is
        two-sided and fresh, else the last minute close.  A symbol without
        minutes covering the session from its start is omitted."""
        from alpaca.data.enums import Adjustment
        from alpaca.data.timeframe import TimeFrame
        cfg = self._data_config
        end = min(asof, session.close)
        if end <= session.open:
            return {}
        delayed = cfg.history_feed == "sip" and cfg.feed != "sip"
        split = end
        if delayed:
            split = asof - timedelta(minutes=cfg.delayed_minutes)
            split = max(session.open, split.replace(second=0, microsecond=0))
        has_head = split > session.open
        head = self._history(symbols, TimeFrame.Minute, session.open, split,
                             Adjustment.RAW) if has_head else {}
        head_label = self.last_history_feed + ("_delayed" if delayed
                                               and self.last_history_feed == "sip" else "")
        tail = self._bars(symbols, TimeFrame.Minute, split, end, cfg.feed,
                          Adjustment.RAW) if split < end else {}
        try:
            quotes = self.latest_quotes(symbols)
        except BrokerError as exc:
            log.warning("quotes unavailable (%s); using minute closes as the reference", exc)
            quotes = {}
        max_age = timedelta(seconds=cfg.max_quote_age_seconds)
        out: dict[str, ProvisionalBar] = {}
        for symbol in dict.fromkeys(symbols):
            early = [bar for bar in head.get(symbol, ())
                     if session.open <= _aware(bar.timestamp) < split]
            late = [bar for bar in tail.get(symbol, ()) if split <= _aware(bar.timestamp) < end]
            if not (early if has_head else late):  # nothing reaching back to the open
                continue
            minutes = sorted(early + late, key=lambda bar: bar.timestamp)
            last = float(minutes[-1].close)
            source = list(dict.fromkeys(([head_label] if early else [])
                                        + ([cfg.feed] if late else [])))
            quote = quotes.get(symbol)
            fresh = (quote is not None and quote.bid > 0 and quote.ask >= quote.bid
                     and _aware(quote.timestamp) >= asof - max_age)
            if fresh:
                last = quote.mid
            source.append("quote" if fresh else "bar_close")
            out[symbol] = ProvisionalBar(
                symbol=symbol, session_date=session.session_date, open=float(minutes[0].open),
                high=max(last, *(float(bar.high) for bar in minutes)),
                low=min(last, *(float(bar.low) for bar in minutes)), last=last,
                volume=sum(float(bar.volume) for bar in minutes), asof=asof,
                bid=quote.bid if fresh else None, ask=quote.ask if fresh else None,
                source="+".join(source))
        return out

    def latest_quotes(self, symbols: Sequence[str]) -> dict[str, Quote]:
        """Latest quote per symbol from the live feed, as reported: a
        one-sided or stale quote is returned as it is, with its timestamp."""
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockLatestQuoteRequest
        client, out = self._data_client(), {}
        wanted = list(dict.fromkeys(symbols))
        for index in range(0, len(wanted), _CHUNK):
            request = StockLatestQuoteRequest(symbol_or_symbols=wanted[index:index + _CHUNK],
                                              feed=DataFeed(self._data_config.feed))
            found = _read("latest quotes", lambda: client.get_stock_latest_quote(request),
                          self._sleep)
            for symbol, raw in found.items():
                out[symbol] = Quote(symbol, float(raw.bid_price or 0.0),
                                    float(raw.ask_price or 0.0), _aware(raw.timestamp))
        return out

    def news(self, symbols: Sequence[str], start: datetime, end: datetime,
             limit_per_symbol: int = 5) -> dict[str, list[NewsItem]]:
        """Recent headlines per symbol, created within [start, end], newest
        first.  News is context for the analyst only, so any failure yields an
        empty result instead of an exception."""
        try:
            from alpaca.data.requests import NewsRequest
            if self._news is None:
                from alpaca.data.historical.news import NewsClient
                self._news = _with_timeout(NewsClient(self._keys().key, self._keys().secret))
            out: dict[str, list[NewsItem]] = {}
            for symbol in dict.fromkeys(symbols):
                request = NewsRequest(symbols=symbol, start=start, end=end, sort="desc",
                                      limit=max(1, min(int(limit_per_symbol), 50)),
                                      include_content=False)
                items = [NewsItem(symbol=symbol, headline=str(raw.headline),
                                  created_at=_aware(raw.created_at), source=str(raw.source or ""),
                                  summary=str(raw.summary or ""), url=str(raw.url or ""))
                         for raw in self._news.get_news(request).data.get("news", ())
                         if start <= _aware(raw.created_at) <= end]
                if items:
                    items.sort(key=lambda item: item.created_at, reverse=True)
                    out[symbol] = items[:limit_per_symbol]
            return out
        except Exception as exc:  # noqa: BLE001 - news must never stop a run
            log.warning("news unavailable (%s)", type(exc).__name__)
            return {}


def _aware(value: datetime) -> datetime:
    """Data timestamps are UTC; attach it when the SDK hands back a naive one."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def connect(config: Config,
            env: Mapping[str, str] = os.environ) -> tuple[AlpacaBroker, AlpacaMarketData]:
    """Build the paper broker and its market data from the environment.  No
    request is sent; the paper lock is checked on the constructed client."""
    _require_paper(config, env)
    credentials = load_credentials(env)
    broker = AlpacaBroker(config, credentials=credentials, env=env)
    if not broker.is_paper():
        raise PaperLockError("the trading client does not point at the paper API")
    return broker, AlpacaMarketData(config, credentials=credentials, calendar=broker.calendar)
