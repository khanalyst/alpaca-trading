"""Shared domain types for the daily book runner.

Every module codes against these types.  Conventions that hold everywhere:

* Prices and money are ``float``; share quantities are whole ``int`` shares
  (fractional shares cannot be sold short, so the book never uses them).
* A *session date* is a ``datetime.date`` in New York time.  Timestamps are
  timezone-aware ``datetime`` objects.
* Daily bars travel as one ``pandas.DataFrame`` per symbol: columns
  ``open, high, low, close, volume`` (floats), a tz-naive normalised
  ``DatetimeIndex`` in ascending order, prices adjusted for splits and
  dividends.  The last row may be the current session's provisional bar.
* Sleeves own lots.  The broker only knows the net position per symbol; the
  journal's open lots must always sum to it.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")

BAR_COLUMNS = ("open", "high", "low", "close", "volume")
# Extra columns of public research bars (``book.public_data``): the price the
# share actually traded at, and the product of the later splits that the
# source's volume is scaled by.  Broker frames never carry them.
RAW_COLUMNS = ("raw_close", "split_factor")


class Side(str, Enum):
    """Direction of a position."""

    LONG = "long"
    SHORT = "short"

    @property
    def sign(self) -> int:
        return 1 if self is Side.LONG else -1


class Group(str, Enum):
    """Instrument group; sizing, caps and cost assumptions key off it."""

    INDEX_ETF = "index_etf"
    SECTOR_ETF = "sector_etf"
    STOCK = "stock"


class SleeveStatus(str, Enum):
    """Evidence status of a sleeve: a label recorded in the decision packet.
    Only DISABLED changes behaviour (the sleeve does not run); size comes
    from the sleeve's ``size_multiplier`` alone, whatever the status."""

    CORE = "core"
    PROBATIONARY = "probationary"
    DISABLED = "disabled"


class Action(str, Enum):
    """Outcome recorded for one sleeve/symbol pair in one close run."""

    ENTER_LONG = "enter_long"
    ENTER_SHORT = "enter_short"
    EXIT = "exit"
    SKIP = "skip"


class RiskMode(str, Enum):
    """Runner state.  Exits continue in every mode except KILLED."""

    RUNNING = "running"
    PAUSED = "paused"                    # operator pause: no entries
    DAILY_LOSS_STOP = "daily_loss_stop"  # no entries for the rest of the session
    DRAWDOWN_PAUSE = "drawdown_pause"    # no entries until the operator resumes
    KILLED = "killed"                    # no orders of any kind


# --------------------------------------------------------------------------
# Instruments and market data
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Instrument:
    symbol: str
    group: Group
    sector: str = ""            # GICS-style sector for stocks and sector ETFs
    tradable: bool = True
    shortable: bool = False
    easy_to_borrow: bool = False


@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: float
    ask: float
    timestamp: datetime

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread_bps(self) -> float:
        mid = self.mid
        return (self.ask - self.bid) / mid * 1e4 if mid > 0 else float("nan")


@dataclass(frozen=True)
class ProvisionalBar:
    """The current session's bar as known at decision time (unadjusted)."""

    symbol: str
    session_date: date
    open: float
    high: float
    low: float
    last: float                 # reference price at decision time
    volume: float
    asof: datetime
    bid: float | None = None
    ask: float | None = None
    source: str = ""            # for example "sip_delayed+iex"


@dataclass(frozen=True)
class NewsItem:
    symbol: str
    headline: str
    created_at: datetime
    source: str = ""
    summary: str = ""
    url: str = ""


@dataclass(frozen=True)
class SessionDay:
    session_date: date
    open: datetime              # tz-aware, New York
    close: datetime             # tz-aware, New York (early closes included)


@dataclass(frozen=True)
class Clock:
    now: datetime
    is_open: bool
    next_open: datetime
    next_close: datetime


# --------------------------------------------------------------------------
# Broker-facing types
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class AccountSnapshot:
    equity: float
    cash: float
    buying_power: float
    last_equity: float          # equity at the previous session close
    shorting_enabled: bool = True
    trading_blocked: bool = False
    account_id_hash: str = ""   # sha256 prefix; never the raw account number


@dataclass(frozen=True)
class BrokerPosition:
    symbol: str
    qty: int                    # signed: negative for a short position
    avg_entry_price: float
    market_value: float
    current_price: float


@dataclass(frozen=True)
class OrderRequest:
    """A single order.  ``client_order_id`` is deterministic, so a retry of the
    same run can never double-submit."""

    client_order_id: str
    symbol: str
    side: str                   # "buy" | "sell"
    qty: int
    type: str = "market"        # "market" | "limit"
    time_in_force: str = "cls"  # "cls" | "day"
    limit_price: float | None = None

    def __post_init__(self) -> None:
        if self.side not in ("buy", "sell"):
            raise ValueError("side must be 'buy' or 'sell'")
        if not isinstance(self.qty, int) or isinstance(self.qty, bool) or self.qty <= 0:
            raise ValueError("qty must be a positive whole number of shares")
        if self.type not in ("market", "limit"):
            raise ValueError("type must be 'market' or 'limit'")
        if self.time_in_force not in ("cls", "day"):
            raise ValueError("time_in_force must be 'cls' or 'day'")
        if self.type == "limit" and not (self.limit_price and self.limit_price > 0):
            raise ValueError("limit orders need a positive limit_price")
        if self.type == "market" and self.limit_price is not None:
            raise ValueError("market orders cannot carry a limit_price")
        if not self.client_order_id or len(self.client_order_id) > 48:
            raise ValueError("client_order_id must be 1 to 48 characters")


OPEN_ORDER_STATUSES = frozenset({
    "new", "accepted", "pending_new", "partially_filled", "accepted_for_bidding",
    "pending_cancel", "pending_replace", "held", "calculated", "done_for_day",
})


@dataclass(frozen=True)
class BrokerOrder:
    client_order_id: str
    broker_order_id: str
    symbol: str
    side: str
    qty: int
    type: str
    time_in_force: str
    status: str                 # Alpaca status string, lower case
    filled_qty: int = 0
    filled_avg_price: float | None = None
    limit_price: float | None = None
    submitted_at: datetime | None = None
    filled_at: datetime | None = None
    reject_reason: str = ""

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_ORDER_STATUSES

    @property
    def is_terminal(self) -> bool:
        return not self.is_open


# --------------------------------------------------------------------------
# Sleeves
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Lot:
    """A slice of a position owned by one sleeve."""

    lot_id: str
    sleeve: str
    symbol: str
    side: Side
    qty: int
    entry_date: date
    entry_price: float
    benchmark_entry_price: float | None = None   # SPY at the same fill
    exit_date: date | None = None
    exit_price: float | None = None
    benchmark_exit_price: float | None = None
    exit_reason: str = ""

    @property
    def is_open(self) -> bool:
        return self.exit_date is None

    @property
    def signed_qty(self) -> int:
        return self.side.sign * self.qty


@dataclass(frozen=True)
class EntryIntent:
    sleeve: str
    symbol: str
    side: Side
    strength: float             # larger means a more extreme signal; ranks entries
    reason: str                 # short reason code, for example "rsi2_below_10"
    signal: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class ExitIntent:
    sleeve: str
    lot_id: str
    symbol: str
    reason: str                 # for example "close_above_sma5", "max_hold"
    signal: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class SleeveSkip:
    """A setup the sleeve saw and chose not to trade (a filter fired)."""

    sleeve: str
    symbol: str
    side: Side
    reason: str                 # for example "event_gap_filter", "below_min_price"
    signal: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class SleeveOutput:
    entries: tuple[EntryIntent, ...] = ()
    exits: tuple[ExitIntent, ...] = ()
    skips: tuple[SleeveSkip, ...] = ()


@dataclass(frozen=True)
class SleeveContext:
    """Everything a sleeve may look at.  Sleeves are pure functions of this."""

    session_date: date
    bars: Mapping[str, Any]                 # symbol -> pandas.DataFrame (see module docstring)
    instruments: Mapping[str, Instrument]
    open_lots: Sequence[Lot]                # this sleeve's open lots only


# --------------------------------------------------------------------------
# Portfolio plan
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Decision:
    """One journal row per sleeve/symbol outcome in a close run.

    ``reason`` is a stable machine code; ``detail`` is a plain-language
    sentence an operator can read without the code.
    """

    sleeve: str
    symbol: str
    action: Action
    side: Side
    qty: int                    # shares to trade for this decision; 0 for a skip
    ref_price: float            # reference price at decision time
    reason: str
    detail: str = ""
    strength: float = 0.0
    lot_id: str | None = None   # set for exits
    signal: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class OrderIntent:
    """The single net order for one symbol in one close run.

    Never crosses through zero: it either reduces the current position
    towards flat or adds in the direction already held (or opens from flat).
    """

    symbol: str
    side: str                   # "buy" | "sell"
    qty: int
    ref_price: float
    parts: tuple[Decision, ...] = ()   # the decisions this order implements


@dataclass(frozen=True)
class Exposure:
    long: float = 0.0           # fractions of equity
    short: float = 0.0

    @property
    def gross(self) -> float:
        return self.long + self.short

    @property
    def net(self) -> float:
        return self.long - self.short


@dataclass(frozen=True)
class BookPlan:
    session_date: date
    decisions: tuple[Decision, ...]
    orders: tuple[OrderIntent, ...]
    exposure_before: Exposure
    exposure_after: Exposure    # assuming every order fills in full


@dataclass(frozen=True)
class FillAllocation:
    """How a filled quantity is attributed to one decision of an order."""

    decision: Decision
    qty: int
    price: float


# --------------------------------------------------------------------------
# Serialisation helper
# --------------------------------------------------------------------------

def to_jsonable(value: Any) -> Any:
    """Convert dataclasses, enums, dates and mappings into JSON-safe values."""
    if is_dataclass(value) and not isinstance(value, type):
        return {key: to_jsonable(item) for key, item in asdict(value).items()}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_jsonable(item) for item in value]
    if isinstance(value, float) and value != value:   # NaN is not valid JSON
        return None
    return value
