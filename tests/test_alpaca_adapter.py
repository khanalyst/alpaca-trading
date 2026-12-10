"""Alpaca adapter tests.  Fake clients stand in for alpaca-py's; the payloads
are parsed by the real SDK models, so attribute names are checked against the
installed version.  Nothing here reaches the network."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest
from alpaca.common.exceptions import APIError
from alpaca.trading import models as sdk
from requests.exceptions import ConnectionError as HttpConnectionError, Timeout

import book.alpaca as adapter
from book.alpaca import (AlpacaBroker, AlpacaMarketData, BrokerError, BrokerRejected,
                         BrokerUnavailable, CredentialsError, FractionalPositionError,
                         NotSent, PaperLockError, connect, load_credentials)
from book.config import Config, DataConfig
from book.interfaces import Broker, MarketData
from book.models import NEW_YORK, UTC, OrderRequest, SessionDay

KEY, SECRET = "PKTESTKEY0000000001", "sEcReTvAlUe0000000000000000000000000002"
CONFIG = Config()
DAY = date(2026, 12, 10)
SESSION = SessionDay(DAY, datetime(2026, 12, 10, 9, 30, tzinfo=NEW_YORK),
                     datetime(2026, 12, 10, 16, 0, tzinfo=NEW_YORK))
NOW = datetime(2026, 12, 10, 15, 44, 10, tzinfo=NEW_YORK)
CID = "bk-20261210-close-SPY-b"


def api_error(status: int, message: str, code: int = 40010001) -> APIError:
    http = SimpleNamespace(response=SimpleNamespace(status_code=status), request=None)
    return APIError(json.dumps({"code": code, "message": message}), http)


def sdk_order(client_order_id: str = CID, **over) -> sdk.Order:
    payload = {"id": str(uuid.uuid4()), "client_order_id": client_order_id,
               "created_at": "2026-12-10T20:44:11Z", "updated_at": "2026-12-10T20:44:11Z",
               "submitted_at": "2026-12-10T20:44:11Z", "filled_at": None, "symbol": "SPY",
               "asset_class": "us_equity", "qty": "10", "filled_qty": "0",
               "filled_avg_price": None, "order_class": "", "order_type": "market",
               "type": "market", "side": "buy", "time_in_force": "cls", "limit_price": None,
               "stop_price": None, "status": "accepted", "extended_hours": False}
    return sdk.Order(**{**payload, **over})


class FakeTrading:
    """Same method names as ``TradingClient``; scripted failures per method."""

    def __init__(self, base_url: str = "https://paper-api.alpaca.markets") -> None:
        self._base_url = base_url
        self.calls: list[tuple[str, object]] = []
        self.failures: dict[str, list[Exception]] = {}
        self.orders: dict[str, sdk.Order] = {}
        self.is_open = True
        self.account_payload = {
            "id": str(uuid.uuid4()), "account_number": "PA3XYZ123456", "status": "ACTIVE",
            "buying_power": "400000", "regt_buying_power": "200000", "cash": "100000.50",
            "equity": "100250.25", "last_equity": "100000", "shorting_enabled": True,
            "trading_blocked": False, "account_blocked": False}
        self.positions: list[dict] = []
        self.assets: dict[str, dict] = {}

    def _call(self, name: str, argument: object = None) -> None:
        self.calls.append((name, argument))
        queue = self.failures.get(name)
        if queue:
            raise queue.pop(0)

    def count(self, name: str) -> int:
        return sum(1 for called, _ in self.calls if called == name)

    def get_clock(self):
        self._call("get_clock")
        return sdk.Clock(timestamp="2026-12-10T15:44:10-05:00", is_open=self.is_open,
                         next_open="2026-12-11T09:30:00-05:00",
                         next_close="2026-12-10T16:00:00-05:00")

    def get_calendar(self, filters=None):
        self._call("get_calendar", filters)
        return [sdk.Calendar(date="2026-12-10", open="09:30", close="16:00"),
                sdk.Calendar(date="2026-12-24", open="09:30", close="13:00")]

    def get_account(self):
        self._call("get_account")
        return sdk.TradeAccount(**self.account_payload)

    def get_all_positions(self):
        self._call("get_all_positions")
        return [sdk.Position(**item) for item in self.positions]

    def get_asset(self, symbol_or_asset_id):
        self._call("get_asset", symbol_or_asset_id)
        if symbol_or_asset_id not in self.assets:
            raise api_error(404, f"asset not found for {symbol_or_asset_id}", 40410000)
        return sdk.Asset(**self.assets[symbol_or_asset_id])

    def submit_order(self, order_data):
        self._call("submit_order", order_data)
        order = sdk_order(order_data.client_order_id, symbol=order_data.symbol,
                          qty=str(order_data.qty), side=order_data.side.value,
                          type=order_data.type.value,
                          time_in_force=order_data.time_in_force.value,
                          limit_price=getattr(order_data, "limit_price", None))
        self.orders[order.client_order_id] = order
        return order

    def get_order_by_client_id(self, client_id):
        self._call("get_order_by_client_id", client_id)
        if client_id not in self.orders:
            raise api_error(404, "order not found", 40410000)
        return self.orders[client_id]

    def get_orders(self, filter=None):
        self._call("get_orders", filter)
        return list(self.orders.values())

    def cancel_order_by_id(self, order_id):
        self._call("cancel_order_by_id", order_id)


def position(symbol: str, qty: str, side: str, price: str = "500") -> dict:
    return {"asset_id": str(uuid.uuid4()), "symbol": symbol, "exchange": "ARCA",
            "asset_class": "us_equity", "avg_entry_price": "498.5", "qty": qty, "side": side,
            "market_value": str(float(qty) * float(price)), "cost_basis": "1",
            "current_price": price}


def asset(symbol: str, **over) -> dict:
    return {"id": str(uuid.uuid4()), "class": "us_equity", "exchange": "ARCA", "symbol": symbol,
            "status": "active", "tradable": True, "marginable": True, "shortable": True,
            "fractionable": True, "borrow_status": "easy_to_borrow", **over}


@pytest.fixture
def trading() -> FakeTrading:
    return FakeTrading()


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def broker(trading, sleeps) -> AlpacaBroker:
    return AlpacaBroker(CONFIG, trading_client=trading, env={}, sleep=sleeps.append)


# ------------------------------------------------------------- paper lock

def test_paper_lock_refuses_everything_but_paper(trading):
    assert isinstance(AlpacaBroker(CONFIG, trading_client=trading, env={}), Broker)
    AlpacaBroker(CONFIG, trading_client=trading, env={"ALPACA_PAPER": "TRUE"})
    for flag in ("false", "0", "no", "", "live"):
        with pytest.raises(PaperLockError, match="ALPACA_PAPER"):
            AlpacaBroker(CONFIG, trading_client=trading, env={"ALPACA_PAPER": flag})
    with pytest.raises(PaperLockError, match="mode"):
        AlpacaBroker(replace(CONFIG, mode="live"), trading_client=trading, env={})
    with pytest.raises(PaperLockError, match="paper API"):
        AlpacaBroker(CONFIG, trading_client=FakeTrading("https://api.alpaca.markets"), env={})
    with pytest.raises(PaperLockError):
        connect(replace(CONFIG, mode="live"), {"ALPACA_API_KEY": KEY, "ALPACA_SECRET_KEY": SECRET})
    with pytest.raises(PaperLockError):
        connect(CONFIG, {"ALPACA_API_KEY": KEY, "ALPACA_SECRET_KEY": SECRET, "ALPACA_PAPER": "0"})


def test_a_client_repointed_at_live_is_refused_before_any_call(broker, trading):
    assert broker.is_paper() is True
    trading._base_url = "https://api.alpaca.markets"
    assert broker.is_paper() is False
    for call in (broker.account, broker.positions, broker.open_orders,
                 lambda: broker.submit(OrderRequest(CID, "SPY", "buy", 1))):
        with pytest.raises(PaperLockError):
            call()
    assert trading.calls == []


def test_connect_builds_real_paper_clients_without_a_request():
    env = {"ALPACA_API_KEY": KEY, "ALPACA_SECRET_KEY": SECRET, "ALPACA_PAPER": "true"}
    broker, data = connect(CONFIG, env)
    assert isinstance(broker, Broker) and isinstance(data, MarketData)
    assert broker.is_paper() is True
    client = broker._client()
    assert type(client).__name__ == "TradingClient"
    assert adapter._host(client) == "paper-api.alpaca.markets" and client._sandbox is True
    assert client._session.request.keywords == {"timeout": adapter._HTTP_TIMEOUT}
    assert data._data_client()._session.request.keywords == {"timeout": adapter._HTTP_TIMEOUT}
    source = inspect.getsource(adapter)
    assert "paper=False" not in source and "url_override" not in source
    assert "TRADING_LIVE" not in source and "//api.alpaca.markets" not in source


# ------------------------------------------------------------ credentials

def test_credentials_from_environment_or_secrets_file(tmp_path):
    assert load_credentials({"ALPACA_API_KEY": f" {KEY} ", "ALPACA_SECRET_KEY": SECRET}) == (
        KEY, SECRET)
    secrets = tmp_path / "alpaca.env"
    secrets.write_text(f"# paper keys\nexport ALPACA_API_KEY='{KEY}'\n\n"
                       f"ALPACA_SECRET_KEY = \"{SECRET}\"\nOTHER=1\n")
    assert load_credentials({"ALPACA_SECRETS_FILE": str(secrets)}) == (KEY, SECRET)
    assert load_credentials({"ALPACA_API_KEY": "FROMENV", "ALPACA_SECRETS_FILE": str(secrets)}) == (
        "FROMENV", SECRET)
    for env in ({}, {"ALPACA_API_KEY": KEY}, {"ALPACA_SECRETS_FILE": str(tmp_path / "missing")}):
        with pytest.raises(CredentialsError) as caught:
            load_credentials(env)
        assert KEY not in str(caught.value)
    with pytest.raises(CredentialsError):
        AlpacaBroker(CONFIG, env={}).account()
    with pytest.raises(CredentialsError):
        AlpacaMarketData(CONFIG).latest_quotes(["SPY"])


def test_an_unreadable_secrets_file_says_who_needs_read_access(tmp_path, monkeypatch):
    secrets = tmp_path / "broker.env"
    secrets.write_text(f"ALPACA_API_KEY={KEY}\nALPACA_SECRET_KEY={SECRET}\n")

    def denied(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(adapter.Path, "read_text", denied)
    with pytest.raises(CredentialsError, match="permission denied for user id .*chgrp 10001"):
        load_credentials({"ALPACA_SECRETS_FILE": str(secrets)})


def test_credentials_never_appear_in_repr_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    env = {"ALPACA_API_KEY": KEY, "ALPACA_SECRET_KEY": SECRET}
    broker, data = connect(CONFIG, env)
    failing = FakeTrading()
    failing.failures["get_account"] = [api_error(403, "forbidden.")]
    noisy = AlpacaBroker(CONFIG, credentials=(KEY, SECRET), trading_client=failing, env=env,
                         sleep=lambda _: None)
    with pytest.raises(BrokerError):
        noisy.account()
    shown = " ".join([repr(broker), str(broker), repr(data), repr(vars(broker)), repr(vars(data)),
                      repr(vars(noisy)), caplog.text])
    assert KEY not in shown and SECRET not in shown
    assert repr(broker) == "AlpacaBroker(paper)"


# ------------------------------------------------------------------ reads

def test_reads_retry_transient_failures_with_backoff(broker, trading, sleeps):
    trading.failures["get_account"] = [HttpConnectionError("reset"), api_error(503, "busy")]
    assert broker.account().equity == 100250.25
    assert trading.count("get_account") == 3 and sleeps == [0.5, 1.0]

    trading.failures["get_clock"] = [Timeout("slow"), api_error(429, "rate"), api_error(504, "gw")]
    with pytest.raises(BrokerUnavailable, match="after 3 attempts") as caught:
        broker.clock()
    assert caught.value.status == 504 and trading.count("get_clock") == 3

    trading.failures["get_all_positions"] = [api_error(403, "forbidden.")]
    with pytest.raises(BrokerError, match="forbidden") as caught:
        broker.positions()
    assert not isinstance(caught.value, BrokerUnavailable) and caught.value.status == 403
    assert trading.count("get_all_positions") == 1          # not retried


def test_account_snapshot_hashes_the_account_number(broker, trading):
    snapshot = broker.account()
    assert snapshot.account_id_hash == hashlib.sha256(b"PA3XYZ123456").hexdigest()[:12]
    assert "PA3XYZ123456" not in repr(snapshot)
    assert (snapshot.equity, snapshot.cash, snapshot.last_equity) == (100250.25, 100000.5, 100000.0)
    assert snapshot.buying_power == 200000.0                # the Reg T figure, not 4x intraday
    assert snapshot.shorting_enabled is True and snapshot.trading_blocked is False

    trading.account_payload.update(regt_buying_power=None, account_blocked=True)
    blocked = broker.account()
    assert blocked.buying_power == 400000.0 and blocked.trading_blocked is True
    trading.account_payload["equity"] = None
    with pytest.raises(BrokerError, match="equity"):
        broker.account()


def test_positions_are_signed_whole_shares(broker, trading):
    trading.positions = [position("SPY", "10", "long"), position("XLF", "-40", "short", "41")]
    held = broker.positions()
    assert (held["SPY"].qty, held["XLF"].qty) == (10, -40)
    assert held["SPY"].avg_entry_price == 498.5 and held["SPY"].current_price == 500.0
    assert held["XLF"].market_value == -1640.0

    trading.positions.append(position("AAPL", "1.5", "long"))
    with pytest.raises(FractionalPositionError, match="AAPL"):
        broker.positions()


def test_asset_flags(broker, trading):
    trading.assets = {"SPY": asset("SPY"),
                      "HTB": asset("HTB", borrow_status="hard_to_borrow"),
                      "OLD": asset("OLD", status="inactive", shortable=False, borrow_status=None)}
    flags = broker.asset_flags(["SPY", "HTB", "OLD", "NOPE", "SPY"])
    assert list(flags) == ["SPY", "HTB", "OLD", "NOPE"]
    assert (flags["SPY"].tradable, flags["SPY"].shortable, flags["SPY"].easy_to_borrow) == (
        True, True, True)
    assert (flags["HTB"].shortable, flags["HTB"].easy_to_borrow) == (True, False)
    assert (flags["OLD"].tradable, flags["OLD"].shortable, flags["OLD"].easy_to_borrow) == (
        False, False, False)
    assert flags["NOPE"].tradable is False
    trading.failures["get_asset"] = [api_error(403, "forbidden.")]
    with pytest.raises(BrokerError):
        broker.asset_flags(["SPY"])


def test_clock_and_calendar_are_timezone_aware(broker, trading):
    clock = broker.clock()
    assert clock.is_open and clock.now == NOW and clock.now.tzinfo is not None
    assert clock.next_close == SESSION.close

    days = broker.calendar(DAY, date(2026, 12, 24))
    request = trading.calls[-1][1]
    assert (request.start, request.end) == (DAY, date(2026, 12, 24))
    assert days[0] == SESSION
    assert days[1].close == datetime(2026, 12, 24, 13, 0, tzinfo=NEW_YORK)   # early close
    assert days[1].close.utcoffset() == timedelta(hours=-5)


# ----------------------------------------------------------------- orders

def test_submit_builds_the_sdk_request_and_maps_the_answer(broker, trading):
    order = broker.submit(OrderRequest(CID, "SPY", "buy", 10))
    sent = trading.calls[-1][1]
    assert type(sent).__name__ == "MarketOrderRequest"
    assert json.loads(sent.model_dump_json(exclude_none=True)) == {
        "symbol": "SPY", "qty": 10.0, "side": "buy", "type": "market", "time_in_force": "cls",
        "client_order_id": CID}
    assert (order.client_order_id, order.symbol, order.side, order.qty) == (CID, "SPY", "buy", 10)
    assert (order.type, order.time_in_force, order.status) == ("market", "cls", "accepted")
    assert order.filled_qty == 0 and order.filled_avg_price is None and order.is_open
    assert isinstance(order.qty, int) and order.broker_order_id
    assert order.submitted_at == datetime(2026, 12, 10, 20, 44, 11, tzinfo=UTC)

    limit = broker.submit(OrderRequest("bk-20261210-close-XLF-s-r1", "XLF", "sell", 25,
                                       type="limit", time_in_force="day", limit_price=41.4849))
    sent = trading.calls[-1][1]
    assert type(sent).__name__ == "LimitOrderRequest" and sent.limit_price == 41.48
    assert sent.side.value == "sell" and sent.time_in_force.value == "day"
    assert (limit.side, limit.type, limit.limit_price) == ("sell", "limit", 41.48)


def test_submit_maps_a_definitive_rejection(broker, trading):
    trading.failures["submit_order"] = [api_error(403, "insufficient buying power", 40310000)]
    with pytest.raises(BrokerRejected) as caught:
        broker.submit(OrderRequest(CID, "SPY", "buy", 10))
    assert caught.value.reason == "insufficient buying power" and caught.value.status == 403
    assert trading.count("submit_order") == 1 and trading.count("get_order_by_client_id") == 0


def test_submit_is_idempotent_on_a_duplicate_client_id(broker, trading):
    trading.orders[CID] = sdk_order(status="partially_filled", filled_qty="4",
                                    filled_avg_price="500.25")
    trading.failures["submit_order"] = [api_error(422, "client_order_id must be unique")]
    order = broker.submit(OrderRequest(CID, "SPY", "buy", 10))
    assert (order.status, order.filled_qty, order.filled_avg_price) == (
        "partially_filled", 4, 500.25)
    assert trading.count("submit_order") == 1


@pytest.mark.parametrize("failure", [Timeout("read timed out"), HttpConnectionError("reset"),
                                     api_error(504, "gateway timeout"), api_error(500, "oops"),
                                     RuntimeError("could not parse the answer")])
def test_ambiguous_submit_failure_is_resolved_by_lookup_not_resend(broker, trading, failure):
    def lost_answer(order_data):
        trading.calls.append(("submit_order", order_data))
        trading.orders[order_data.client_order_id] = sdk_order(order_data.client_order_id)
        raise failure

    trading.submit_order = lost_answer
    order = broker.submit(OrderRequest(CID, "SPY", "buy", 10))
    assert order.client_order_id == CID and order.status == "accepted"
    assert trading.count("submit_order") == 1                # never sent twice


def test_ambiguous_submit_failure_without_an_order_is_unavailable(broker, trading, sleeps):
    trading.failures["submit_order"] = [Timeout("read timed out")]
    with pytest.raises(BrokerUnavailable, match="outcome unknown"):
        broker.submit(OrderRequest(CID, "SPY", "buy", 10))
    assert trading.count("submit_order") == 1

    trading.failures["submit_order"] = [api_error(504, "gateway timeout")]
    trading.failures["get_order_by_client_id"] = [Timeout("slow")] * 3
    with pytest.raises(BrokerUnavailable, match="after 3 attempts"):
        broker.submit(OrderRequest(CID, "SPY", "buy", 10))
    assert trading.count("submit_order") == 2                # one per call, never retried


def test_nothing_is_sent_when_the_market_is_closed(broker, trading):
    trading.is_open = False
    with pytest.raises(BrokerRejected, match="closed"):
        broker.submit(OrderRequest(CID, "SPY", "buy", 10))
    assert trading.count("submit_order") == 0

    trading.orders[CID] = sdk_order(status="filled", filled_qty="10", filled_avg_price="501",
                                    filled_at="2026-12-10T21:00:01Z")
    order = broker.submit(OrderRequest(CID, "SPY", "buy", 10))   # already there: returned
    assert order.status == "filled" and order.filled_qty == 10 and order.is_terminal
    assert order.filled_at == datetime(2026, 12, 10, 21, 0, 1, tzinfo=UTC)
    assert trading.count("submit_order") == 0

    # An unreadable clock stops the submission before any POST, so the id is
    # not tainted as unanswered: NotSent, never BrokerUnavailable.
    trading.failures["get_clock"] = [Timeout("slow")] * 3
    with pytest.raises(NotSent, match="clock could not be read"):
        broker.submit(OrderRequest("bk-20261210-close-QQQ-b", "QQQ", "buy", 1))
    assert trading.count("submit_order") == 0


def test_get_order_and_open_orders(broker, trading):
    assert broker.get_order("bk-missing") is None
    trading.orders = {
        CID: sdk_order(side="sell_short", status="expired", filled_qty="3",
                       filled_avg_price="499.5"),
        "manual-1": sdk_order("manual-1", symbol="AAPL", qty="0.5", filled_qty="0.25",
                              status="new", type="limit", limit_price="250.129"),
        "manual-2": sdk_order("manual-2", symbol="MSFT", qty=None, notional="100", status="new")}
    mine = broker.get_order(CID)
    assert (mine.side, mine.status, mine.filled_qty, mine.is_terminal) == ("sell", "expired", 3,
                                                                           True)
    listed = {order.client_order_id: order for order in broker.open_orders()}
    request = trading.calls[-1][1]
    assert request.status.value == "open" and request.limit == 500
    assert (listed["manual-1"].qty, listed["manual-1"].filled_qty) == (1, 1)   # rounded up
    assert listed["manual-1"].limit_price == 250.129 and listed["manual-2"].qty == 0

    trading.orders[CID] = sdk_order(qty="10.5")
    with pytest.raises(BrokerError, match="fractional"):    # never for one of our own
        broker.get_order(CID)
    trading.failures["get_order_by_client_id"] = [api_error(403, "forbidden.")]
    with pytest.raises(BrokerError):
        broker.get_order(CID)


def test_cancel(broker, trading):
    broker.cancel("bk-missing")                             # unknown: nothing to do
    trading.orders[CID] = sdk_order(status="filled", filled_qty="10")
    broker.cancel(CID)                                      # finished: nothing to do
    assert trading.count("cancel_order_by_id") == 0

    trading.orders[CID] = working = sdk_order()
    broker.cancel(CID)
    assert trading.calls[-1] == ("cancel_order_by_id", str(working.id))

    trading.failures["cancel_order_by_id"] = [api_error(422, "order is not cancelable")]
    broker.cancel(CID)                                      # filled in the meantime: fine
    trading.failures["cancel_order_by_id"] = [Timeout("slow")]
    with pytest.raises(BrokerUnavailable):
        broker.cancel(CID)
    assert trading.count("cancel_order_by_id") == 3         # one per call, never retried
    with pytest.raises(ValueError, match="foreign"):
        broker.cancel("manual-1")


# ------------------------------------------------------------ market data

def bar(ts: datetime, o: float, h: float, lo: float, c: float, v: float) -> SimpleNamespace:
    return SimpleNamespace(timestamp=ts.astimezone(UTC), open=o, high=h, low=lo, close=c, volume=v)


def at(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 12, 10, hour, minute, second, tzinfo=NEW_YORK)


def midnight(day: int) -> datetime:
    return datetime(2026, 12, day, tzinfo=NEW_YORK)


class FakeData:
    """Serves bars per (feed, timeframe) and honours the request window."""

    def __init__(self) -> None:
        self.bars: dict[tuple[str, str], dict[str, list]] = {}
        self.quotes: dict[str, SimpleNamespace] = {}
        self.requests: list = []
        self.refuse_sip = False
        self.failures: list[Exception] = []

    def get_stock_bars(self, request_params):
        self.requests.append(request_params)
        if self.failures:
            raise self.failures.pop(0)
        feed, frame = request_params.feed.value, str(request_params.timeframe)
        if feed == "sip" and self.refuse_sip:
            raise api_error(403, "subscription does not permit querying recent SIP data", 42210000)
        start = request_params.start.replace(tzinfo=UTC)
        end = request_params.end.replace(tzinfo=UTC)
        table = self.bars.get((feed, frame), {})
        return SimpleNamespace(data={
            symbol: [item for item in table[symbol] if start <= item.timestamp <= end]
            for symbol in request_params.symbol_or_symbols if symbol in table})

    def get_stock_latest_quote(self, request_params):
        self.requests.append(request_params)
        return {symbol: self.quotes[symbol] for symbol in request_params.symbol_or_symbols
                if symbol in self.quotes}


DAILY = {"SPY": [bar(midnight(8), 590, 595, 588, 594, 5e7),
                 bar(midnight(9), 594, 599, 592, 598, 6e7),
                 bar(midnight(10), 598, 603, 596, 601, 4e7)],
         "XLF": [bar(midnight(9), 41, 42, 40.5, 41.5, 3e7)]}


def market_data(feed: FakeData, now: datetime = NOW, config: Config = CONFIG,
                **kwargs) -> AlpacaMarketData:
    return AlpacaMarketData(config, data_client=feed, now=lambda: now, sleep=lambda _: None,
                            **kwargs)


def test_daily_bars_are_completed_sessions_in_contract_format():
    feed = FakeData()
    feed.bars[("sip", "1Day")] = DAILY
    data = market_data(feed, calendar=lambda start, end: [SESSION])
    frames = data.daily_bars(["SPY", "XLF", "NOPE"], date(2026, 12, 1), DAY)

    request = feed.requests[0]
    assert request.feed.value == "sip" and request.adjustment.value == "all"
    assert str(request.timeframe) == "1Day" and request.symbol_or_symbols == ["SPY", "XLF", "NOPE"]
    assert request.start == datetime(2026, 12, 1, 5, 0)     # New York midnight, sent as UTC
    assert request.end.replace(tzinfo=UTC) == NOW - timedelta(minutes=16)   # free-plan window

    assert sorted(frames) == ["SPY", "XLF"]                 # no data: absent
    spy = frames["SPY"]
    assert list(spy.columns) == ["open", "high", "low", "close", "volume"]
    assert list(spy.index) == [pd.Timestamp("2026-12-08"), pd.Timestamp("2026-12-09")]
    assert spy.index.tz is None and spy.index.is_monotonic_increasing
    assert all(str(kind) == "float64" for kind in spy.dtypes)
    assert spy.loc["2026-12-09"].tolist() == [594.0, 599.0, 592.0, 598.0, 6e7]
    assert data.last_history_feed == "sip"
    assert data.daily_bars(["SPY"], date(2026, 12, 9), date(2026, 12, 9))["SPY"].shape == (1, 5)


@pytest.mark.parametrize("now, expected_last", [
    (at(15, 59, 59), "2026-12-09"),      # session still open
    (at(16, 12), "2026-12-09"),          # closed, but the delayed feed cannot hold the close yet
    (at(16, 16), "2026-12-10"),
])
def test_todays_daily_bar_appears_only_when_it_can_be_final(now, expected_last):
    feed = FakeData()
    feed.bars[("sip", "1Day")] = DAILY
    frames = market_data(feed, now=now, calendar=lambda start, end: [SESSION]).daily_bars(
        ["SPY"], date(2026, 12, 1), DAY)
    assert frames["SPY"].index[-1] == pd.Timestamp(expected_last)


def test_daily_bars_respect_an_early_close_and_survive_a_calendar_outage():
    feed = FakeData()
    feed.bars[("sip", "1Day")] = DAILY
    early = SessionDay(DAY, SESSION.open, at(13, 0))
    frames = market_data(feed, now=at(13, 16), calendar=lambda start, end: [early]).daily_bars(
        ["SPY"], date(2026, 12, 1), DAY)
    assert frames["SPY"].index[-1] == pd.Timestamp("2026-12-10")

    def down(start, end):
        raise BrokerUnavailable("calendar failed")

    for calendar in (down, None):                           # falls back to a 16:00 close
        frames = market_data(feed, now=at(13, 16), calendar=calendar).daily_bars(
            ["SPY"], date(2026, 12, 1), DAY)
        assert frames["SPY"].index[-1] == pd.Timestamp("2026-12-09")


def test_daily_bars_fall_back_to_the_live_feed_when_the_plan_refuses_sip(caplog):
    feed = FakeData()
    feed.refuse_sip = True
    feed.bars[("iex", "1Day")] = DAILY
    data = market_data(feed, now=at(16, 1), calendar=lambda start, end: [SESSION])
    frames = data.daily_bars(["SPY"], date(2026, 12, 1), DAY)
    assert [request.feed.value for request in feed.requests] == ["sip", "iex"]
    assert data.last_history_feed == "iex" and "refused sip history" in caplog.text
    assert frames["SPY"].index[-1] == pd.Timestamp("2026-12-10")   # the live feed has no delay

    feed.failures = [api_error(403, "forbidden.")]          # any other refusal is an error
    with pytest.raises(BrokerError, match="forbidden"):
        data.daily_bars(["SPY"], date(2026, 12, 1), DAY)
    feed.failures = [Timeout("slow"), Timeout("slow"), Timeout("slow")]
    with pytest.raises(BrokerUnavailable):
        data.daily_bars(["SPY"], date(2026, 12, 1), DAY)

    same = replace(CONFIG, data=DataConfig(feed="sip", history_feed="sip"))
    with pytest.raises(BrokerError, match="subscription"):  # nothing to fall back to
        market_data(feed, config=same).daily_bars(["SPY"], date(2026, 12, 1), DAY)


def quote(bid: float, ask: float, ts: datetime) -> SimpleNamespace:
    return SimpleNamespace(bid_price=bid, ask_price=ask, timestamp=ts.astimezone(UTC))


def minute_feed() -> FakeData:
    feed = FakeData()
    feed.bars[("sip", "1Min")] = {
        "SPY": [bar(at(9, 30), 100, 101, 99.5, 100.5, 1000),
                bar(at(12, 0), 100.5, 103, 100, 102, 2000),
                bar(at(15, 27), 102, 102.2, 101.4, 101.5, 500),
                bar(at(15, 28), 900, 999, 1, 900, 9e9)],    # at the split: belongs to the live feed
        "DIA": [bar(at(9, 30), 50, 50.5, 49.9, 50.2, 300)]}
    feed.bars[("iex", "1Min")] = {
        "SPY": [bar(at(15, 0), 1, 999, 1, 1, 9e9),          # before the split: ignored
                bar(at(15, 28), 101.5, 101.8, 101.2, 101.6, 30),
                bar(at(15, 43), 101.6, 101.9, 101.6, 101.7, 20)],
        "QQQ": [bar(at(15, 40), 400, 401, 399, 400.5, 10)]}  # no history minutes: unusable
    feed.quotes = {"SPY": quote(101.95, 102.05, at(15, 44, 5)),
                   "DIA": quote(0.0, 50.3, at(15, 44, 5)),   # one-sided
                   "QQQ": quote(400.4, 400.6, at(15, 44, 5))}
    return feed


def test_session_bars_merge_delayed_history_with_live_minutes():
    feed = minute_feed()
    bars = market_data(feed).session_bars(["SPY", "DIA", "QQQ", "NOPE"], SESSION, NOW)

    head, tail = feed.requests[0], feed.requests[1]
    assert (head.feed.value, str(head.timeframe), head.adjustment.value) == ("sip", "1Min", "raw")
    assert head.start.replace(tzinfo=UTC) == SESSION.open
    assert head.end.replace(tzinfo=UTC) == at(15, 28)       # asof minus 16 minutes, floored
    assert (tail.feed.value, tail.adjustment.value) == ("iex", "raw")
    assert tail.start.replace(tzinfo=UTC) == at(15, 28) and tail.end.replace(tzinfo=UTC) == NOW

    assert sorted(bars) == ["DIA", "SPY"]
    spy = bars["SPY"]
    assert (spy.open, spy.high, spy.low, spy.volume) == (100.0, 103.0, 99.5, 3550.0)
    assert spy.last == pytest.approx(102.0) and (spy.bid, spy.ask) == (101.95, 102.05)
    assert spy.source == "sip_delayed+iex+quote"
    assert spy.session_date == DAY and spy.asof == NOW and spy.symbol == "SPY"
    dia = bars["DIA"]
    assert dia.last == 50.2 and dia.bid is None and dia.ask is None
    assert dia.source == "sip_delayed+bar_close"


def test_session_bar_reference_price_rules():
    feed = minute_feed()
    feed.quotes["SPY"] = quote(101.95, 102.05, at(15, 42, 9))        # 121 s old: stale
    stale = market_data(feed).session_bars(["SPY"], SESSION, NOW)["SPY"]
    assert stale.last == 101.7 and stale.bid is None
    assert stale.source == "sip_delayed+iex+bar_close"

    feed.quotes["SPY"] = quote(103.9, 104.1, at(15, 44, 5))          # above the day's high
    assert market_data(feed).session_bars(["SPY"], SESSION, NOW)["SPY"].high == pytest.approx(104.0)
    feed.quotes["SPY"] = quote(98.9, 99.1, at(15, 44, 5))            # below the day's low
    assert market_data(feed).session_bars(["SPY"], SESSION, NOW)["SPY"].low == pytest.approx(99.0)
    feed.quotes["SPY"] = quote(102.1, 101.9, at(15, 44, 5))          # crossed: not usable
    assert market_data(feed).session_bars(["SPY"], SESSION, NOW)["SPY"].last == 101.7

    feed.get_stock_latest_quote = lambda request: (_ for _ in ()).throw(api_error(500, "oops"))
    assert market_data(feed).session_bars(["SPY"], SESSION, NOW)["SPY"].last == 101.7
    assert market_data(feed).session_bars(["SPY"], SESSION, SESSION.open) == {}


def test_session_bars_use_the_live_feed_alone_when_it_is_all_there_is():
    feed = minute_feed()
    feed.refuse_sip = True
    feed.bars[("iex", "1Min")]["SPY"].insert(0, bar(at(9, 30), 100.1, 100.9, 99.9, 100.4, 15))
    data = market_data(feed)
    spy = data.session_bars(["SPY"], SESSION, NOW)["SPY"]
    assert [request.feed.value for request in feed.requests[:3]] == ["sip", "iex", "iex"]
    assert spy.source == "iex+quote" and data.last_history_feed == "iex"
    assert (spy.open, spy.volume) == (100.1, 9e9 + 15 + 30 + 20)

    early = minute_feed()                                   # 10 minutes in: no delayed history yet
    early.bars[("iex", "1Min")]["SPY"] = [bar(at(9, 30), 100.1, 100.9, 99.9, 100.4, 15)]
    early.quotes = {}
    spy = market_data(early, now=at(9, 40)).session_bars(["SPY"], SESSION, at(9, 40))["SPY"]
    assert [request.feed.value for request in early.requests[:1]] == ["iex"]
    assert spy.source == "iex+bar_close" and spy.last == 100.4


def test_latest_quotes(sleeps):
    feed = minute_feed()
    quotes = market_data(feed).latest_quotes(["SPY", "DIA", "NOPE"])
    request = feed.requests[-1]
    assert request.feed.value == "iex" and request.symbol_or_symbols == ["SPY", "DIA", "NOPE"]
    assert sorted(quotes) == ["DIA", "SPY"]
    assert quotes["SPY"].mid == pytest.approx(102.0) and quotes["SPY"].timestamp == at(15, 44, 5)
    assert quotes["SPY"].spread_bps == pytest.approx(9.8, abs=0.01)
    assert quotes["DIA"].bid == 0.0                          # reported as it is


class FakeNews:
    def __init__(self, items: list) -> None:
        self.items, self.requests = items, []

    def get_news(self, request_params):
        self.requests.append(request_params)
        return SimpleNamespace(data={"news": [item for item in self.items
                                              if request_params.symbols in item.symbols]})


def article(headline: str, created: datetime, symbols: list[str], url: str | None = "https://x/y"):
    return SimpleNamespace(headline=headline, created_at=created.astimezone(UTC), symbols=symbols,
                           source="wire", summary="summary", url=url)


def test_news_is_bounded_in_time_and_never_raises(caplog):
    start, end = NOW - timedelta(hours=72), NOW
    items = [article("newest", NOW - timedelta(minutes=1), ["SPY"], url=None),
             article("too new", NOW + timedelta(seconds=1), ["SPY"]),
             article("too old", start - timedelta(seconds=1), ["SPY"]),
             article("older", NOW - timedelta(hours=5), ["SPY", "XLF"]),
             article("oldest", NOW - timedelta(hours=50), ["SPY"])]
    client = FakeNews(items)
    data = AlpacaMarketData(CONFIG, news_client=client)
    found = data.news(["SPY", "XLF", "QQQ"], start, end, limit_per_symbol=2)
    assert [item.headline for item in found["SPY"]] == ["newest", "older"]
    assert [item.headline for item in found["XLF"]] == ["older"] and "QQQ" not in found
    assert found["SPY"][0].url == "" and found["SPY"][0].symbol == "SPY"
    assert found["SPY"][0].created_at.tzinfo is not None
    request = client.requests[0]
    assert request.symbols == "SPY" and request.limit == 2 and request.sort == "desc"
    assert request.include_content is False

    client.get_news = lambda request: (_ for _ in ()).throw(RuntimeError("feed down"))
    assert data.news(["SPY"], start, end) == {}
    assert "news unavailable" in caplog.text
    assert AlpacaMarketData(CONFIG).news(["SPY"], start, end) == {}     # no credentials: still {}
