"""Protocols that separate the book logic from the outside world.

``Broker`` and ``MarketData`` have three implementations: the Alpaca adapter
(``book.alpaca``), the deterministic simulator used by tests and replays
(``book.sim``), and whatever a test fakes inline.  ``Sleeve`` is implemented
by the rule classes in ``book.sleeves``.  ``Notifier`` is implemented by
``book.alerts``.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from .models import (AccountSnapshot, BrokerOrder, BrokerPosition, Clock, Instrument,
                     NewsItem, OrderRequest, ProvisionalBar, Quote, SessionDay,
                     SleeveContext, SleeveOutput)


@runtime_checkable
class Broker(Protocol):
    """Trading account access.  Implementations must refuse a live endpoint
    unless the paper lock is explicitly released (see ``book.alpaca``)."""

    def is_paper(self) -> bool: ...

    def clock(self) -> Clock: ...

    def calendar(self, start: date, end: date) -> list[SessionDay]: ...

    def account(self) -> AccountSnapshot: ...

    def positions(self) -> dict[str, BrokerPosition]: ...

    def asset_flags(self, symbols: Sequence[str]) -> dict[str, Instrument]:
        """Return tradable/shortable/easy-to-borrow flags.  ``group`` and
        ``sector`` on the returned instruments are placeholders; the universe
        module merges the flags into its own instruments."""
        ...

    def submit(self, request: OrderRequest) -> BrokerOrder:
        """Submit an order.  Idempotent on ``client_order_id``: if the broker
        already holds an order with that id, return it instead of raising."""
        ...

    def get_order(self, client_order_id: str) -> BrokerOrder | None: ...

    def open_orders(self) -> list[BrokerOrder]: ...

    def cancel(self, client_order_id: str) -> None: ...


@runtime_checkable
class MarketData(Protocol):
    def daily_bars(self, symbols: Sequence[str], start: date, end: date) -> dict[str, Any]:
        """Completed sessions only, split and dividend adjusted, one
        ``pandas.DataFrame`` per symbol (see ``book.models`` conventions).
        Symbols without data are absent from the result."""
        ...

    def session_bars(self, symbols: Sequence[str], session: SessionDay,
                     asof: datetime) -> dict[str, ProvisionalBar]:
        """The current session's bar per symbol as known at ``asof``."""
        ...

    def latest_quotes(self, symbols: Sequence[str]) -> dict[str, Quote]: ...

    def news(self, symbols: Sequence[str], start: datetime, end: datetime,
             limit_per_symbol: int = 5) -> dict[str, list[NewsItem]]: ...


@runtime_checkable
class Sleeve(Protocol):
    """A trading rule.  ``evaluate`` must be a pure, deterministic function of
    its context so that the backtest and the live runner share one code path."""

    name: str

    def symbols(self, instruments: Mapping[str, Instrument]) -> list[str]:
        """The subset of the universe this sleeve trades."""
        ...

    def evaluate(self, ctx: SleeveContext) -> SleeveOutput: ...


@runtime_checkable
class Notifier(Protocol):
    def send(self, level: str, title: str, body: str = "", *, key: str | None = None) -> bool:
        """Send an operator alert.  ``level`` is "info", "warning" or
        "critical".  ``key`` de-duplicates repeats.  Never raises."""
        ...
