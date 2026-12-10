"""Simulator tests: clock and calendar, order rules, fills and accounting."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pandas as pd
import pytest

from book.alpaca import BrokerRejected
from book.interfaces import Broker, MarketData
from book.models import NEW_YORK, Group, Instrument, NewsItem, OrderRequest
from book.sim import SimBroker, SimMarketData, SimWorld

D1, D2, D3 = date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 10)


def frame(rows: dict[date, tuple[float, float, float, float]]) -> pd.DataFrame:
    """Daily bars from {day: (open, high, low, close)} with a fixed volume."""
    return pd.DataFrame([[*values, 1e6] for values in rows.values()],
                        index=pd.DatetimeIndex([pd.Timestamp(day) for day in rows]),
                        columns=["open", "high", "low", "close", "volume"], dtype=float)


def bars() -> dict[str, pd.DataFrame]:
    return {"SPY": frame({D1: (99, 101, 98, 100), D2: (101, 111, 100, 110),
                          D3: (109, 112, 98, 99)}),
            "XLF": frame({D1: (51, 52, 49, 50), D2: (50, 50.5, 44, 45), D3: (45, 49, 45, 48)}),
            "NEW": frame({D2: (10, 11, 9, 10), D3: (10, 12, 10, 12)})}     # lists on day 2


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), NEW_YORK)


def order(symbol: str, side: str, qty: int, *, day: date = D1, kind: str = "close",
          **kwargs) -> OrderRequest:
    return OrderRequest(f"bk-{day:%Y%m%d}-{kind}-{symbol}-{side[0]}", symbol, side, qty, **kwargs)


@pytest.fixture
def world() -> SimWorld:
    return SimWorld(bars())


@pytest.fixture
def broker(world) -> SimBroker:
    return SimBroker(world)


@pytest.fixture
def data(world) -> SimMarketData:
    return SimMarketData(world)


def test_views_satisfy_the_protocols(broker, data):
    assert isinstance(broker, Broker) and isinstance(data, MarketData)
    assert broker.is_paper() is True


def test_world_validates_its_inputs():
    with pytest.raises(ValueError, match="calendar symbol"):
        SimWorld({"XLF": bars()["XLF"]})
    bad = bars()
    bad["XLF"] = bad["XLF"][["close", "open", "high", "low", "volume"]]
    with pytest.raises(ValueError, match="contract format"):
        SimWorld(bad)
    world = SimWorld(bars())
    with pytest.raises(ValueError, match="timezone-aware"):
        world.set_time(datetime(2026, 12, 8, 10, 0))
    world.set_time(at(D1, 10))
    with pytest.raises(ValueError, match="backwards"):
        world.set_time(at(D1, 9, 59))


def test_calendar_and_clock(broker, world):
    days = broker.calendar(D1, D3)
    assert [item.session_date for item in days] == [D1, D2, D3]
    assert days[0].open == at(D1, 9, 30) and days[0].close == at(D1, 16)
    assert broker.calendar(D2, D2) == [days[1]] and world.session(D2) == days[1]
    assert world.session(date(2026, 12, 12)) is None

    clock = broker.clock()                                  # midnight before the first session
    assert not clock.is_open and clock.next_open == at(D1, 9, 30) and clock.next_close == at(D1, 16)
    world.set_time(at(D1, 9, 30))
    clock = broker.clock()
    assert clock.is_open and clock.now == at(D1, 9, 30)
    assert clock.next_close == at(D1, 16) and clock.next_open == at(D2, 9, 30)
    world.set_time(at(D1, 16))
    clock = broker.clock()
    assert not clock.is_open and clock.next_open == at(D2, 9, 30) and clock.next_close == at(D2, 16)
    world.set_time(at(D3, 17))                              # past the data: the next weekday
    clock = broker.clock()
    assert not clock.is_open and clock.next_open == at(date(2026, 12, 11), 9, 30)


def test_early_close_moves_the_close_and_the_cutoff():
    world = SimWorld(bars(), early_closes={D2})
    broker = SimBroker(world)
    assert world.session(D2).close == at(D2, 13) and world.session(D1).close == at(D1, 16)
    world.set_time(at(D2, 12, 49))
    broker.submit(order("SPY", "buy", 1, day=D2))
    world.set_time(at(D2, 12, 50))
    with pytest.raises(BrokerRejected, match="cutoff"):
        broker.submit(order("XLF", "buy", 1, day=D2))
    world.set_time(at(D2, 13))
    filled = broker.get_order(order("SPY", "buy", 1, day=D2).client_order_id)
    assert filled.status == "filled" and filled.filled_at == at(D2, 13)
    assert not broker.clock().is_open


def test_market_data_never_shows_the_future(data, world):
    assert data.daily_bars(["SPY"], D1, D3) == {}
    assert data.session_bars(["SPY"], world.session(D1), at(D1, 9)) == {}
    assert data.latest_quotes(["SPY"]) == {}

    world.set_time(at(D2, 15, 44))
    history = data.daily_bars(["SPY", "XLF", "NEW", "NOPE"], D1, D3)
    assert sorted(history) == ["SPY", "XLF"]                # NEW has no completed session yet
    assert list(history["SPY"].index) == [pd.Timestamp(D1)]
    assert history["SPY"].loc[pd.Timestamp(D1)].tolist() == [99.0, 101.0, 98.0, 100.0, 1e6]
    history["SPY"].iloc[0, 0] = -1.0                        # a copy: the world is untouched
    assert data.daily_bars(["SPY"], D1, D3)["SPY"].iloc[0, 0] == 99.0
    assert data.daily_bars(["SPY"], D2, D3) == {}

    world.set_time(at(D2, 16))
    assert list(data.daily_bars(["SPY"], D1, D3)["SPY"].index) == [pd.Timestamp(D1),
                                                                   pd.Timestamp(D2)]
    assert list(data.daily_bars(["SPY"], D2, D2)["SPY"].index) == [pd.Timestamp(D2)]


def test_provisional_bar_matches_the_final_bar_by_default(data, world):
    world.set_time(at(D2, 15, 44))
    bar = data.session_bars(["SPY", "NEW", "NOPE"], world.session(D2), at(D2, 15, 44))
    assert sorted(bar) == ["NEW", "SPY"]
    spy = bar["SPY"]
    assert (spy.open, spy.high, spy.low, spy.last, spy.volume) == (101.0, 111.0, 100.0, 110.0, 1e6)
    assert spy.session_date == D2 and spy.asof == at(D2, 15, 44) and spy.source == "sim"
    assert spy.bid == pytest.approx(110 * (1 - 1e-4)) and spy.ask == pytest.approx(110 * (1 + 1e-4))

    quote = data.latest_quotes(["SPY", "NOPE"])["SPY"]
    assert quote.mid == pytest.approx(110.0) and quote.spread_bps == pytest.approx(2.0)
    assert quote.timestamp == at(D2, 15, 44)
    # Session bars for a session that has not opened yet are not available.
    assert data.session_bars(["SPY"], world.session(D3), at(D2, 15, 44)) == {}


def test_drift_moves_the_decision_price_but_not_the_fill(data, broker, world):
    world.set_drift_bps(100)                                # every symbol: +1%
    world.set_drift_bps(-200, "XLF")
    world.set_time(at(D2, 15, 44))
    bar = data.session_bars(["SPY", "XLF"], world.session(D2), world.now)
    assert bar["SPY"].last == pytest.approx(111.1) and bar["SPY"].high == pytest.approx(111.1)
    assert bar["XLF"].last == pytest.approx(44.1) and bar["XLF"].low == pytest.approx(44.0)
    assert data.latest_quotes(["SPY"])["SPY"].mid == pytest.approx(111.1)
    broker.submit(order("SPY", "buy", 10, day=D2))
    world.set_time(at(D2, 16))
    assert broker.get_order("bk-20261209-close-SPY-b").filled_avg_price == 110.0


def test_moc_orders_respect_the_cutoff_and_fill_at_the_close(broker, world):
    with pytest.raises(BrokerRejected, match="market is closed"):
        broker.submit(order("SPY", "buy", 10))
    world.set_time(at(D1, 15, 49))
    accepted = broker.submit(order("SPY", "buy", 10))
    assert accepted.status == "accepted" and accepted.is_open and accepted.filled_qty == 0
    assert accepted.submitted_at == at(D1, 15, 49) and accepted.broker_order_id == "sim-1"
    assert broker.open_orders() == [accepted] and broker.positions() == {}

    world.set_time(at(D1, 15, 50))                          # the default cutoff is 10 minutes
    with pytest.raises(BrokerRejected, match="cutoff"):
        broker.submit(order("XLF", "buy", 10))
    assert broker.get_order("bk-20261208-close-XLF-b") is None

    world.set_time(at(D1, 15, 59))
    assert broker.get_order(accepted.client_order_id).status == "accepted"
    world.set_time(at(D1, 16))
    filled = broker.get_order(accepted.client_order_id)
    assert (filled.status, filled.filled_qty, filled.filled_avg_price) == ("filled", 10, 100.0)
    assert filled.filled_at == at(D1, 16) and filled.is_terminal and broker.open_orders() == []
    assert broker.positions()["SPY"].qty == 10

    with pytest.raises(BrokerRejected, match="market is closed"):
        broker.submit(order("XLF", "buy", 1))


def test_submit_is_idempotent_on_the_client_order_id(broker, world):
    world.set_time(at(D1, 15, 44))
    first = broker.submit(order("SPY", "buy", 10))
    again = broker.submit(order("SPY", "buy", 99))          # same id: the first order stands
    assert again == first and len(broker.open_orders()) == 1
    world.set_time(at(D1, 16))
    after = broker.submit(order("SPY", "buy", 10))          # even after the close
    assert after.status == "filled" and broker.positions()["SPY"].qty == 10


def test_accounting_matches_a_hand_checked_example(broker, world):
    world.set_time(at(D1, 15, 44))
    broker.submit(order("SPY", "buy", 100))
    broker.submit(order("XLF", "sell", 200))                # opens a short
    start = broker.account()
    assert (start.equity, start.cash, start.last_equity) == (100_000.0, 100_000.0, 100_000.0)

    # Day 1 close: buy 100 SPY at 100 (-10,000), short 200 XLF at 50 (+10,000).
    world.set_time(at(D1, 16))
    account, held = broker.account(), broker.positions()
    assert account.cash == 100_000.0 and account.equity == 100_000.0
    assert (held["SPY"].qty, held["SPY"].avg_entry_price, held["SPY"].market_value) == (
        100, 100.0, 10_000.0)
    assert (held["XLF"].qty, held["XLF"].avg_entry_price, held["XLF"].market_value) == (
        -200, 50.0, -10_000.0)
    assert account.buying_power == 2 * 100_000.0 - 20_000.0
    assert account.last_equity == 100_000.0 and account.account_id_hash == "sim"

    # Day 2 at the close marks: SPY 110 (+1,000), XLF 45 (+1,000 on the short).
    world.set_time(at(D2, 15, 44))
    account = broker.account()
    assert account.equity == 102_000.0 and account.last_equity == 100_000.0
    assert broker.positions()["XLF"].current_price == 45.0
    broker.submit(order("SPY", "sell", 100, day=D2))
    broker.submit(order("XLF", "buy", 200, day=D2))
    world.set_time(at(D2, 16))
    account = broker.account()
    # Sell 100 SPY at 110 (+11,000), cover 200 XLF at 45 (-9,000).
    assert account.cash == 102_000.0 and account.equity == 102_000.0
    assert broker.positions() == {} and account.buying_power == 204_000.0
    assert account.last_equity == 100_000.0                 # until the next day starts

    world.set_time(at(D3, 9, 0))
    assert broker.account().last_equity == 102_000.0


def test_average_price_when_adding_and_reducing(broker, world):
    world.set_time(at(D1, 15, 44))
    broker.submit(order("SPY", "buy", 10))
    world.set_time(at(D2, 15, 44))
    broker.submit(order("SPY", "buy", 30, day=D2))
    world.set_time(at(D3, 15, 44))
    assert broker.positions()["SPY"].avg_entry_price == pytest.approx((10 * 100 + 30 * 110) / 40)
    broker.submit(order("SPY", "sell", 15, day=D3))
    world.set_time(at(D3, 16))
    held = broker.positions()["SPY"]
    assert held.qty == 25 and held.avg_entry_price == pytest.approx(107.5)   # unchanged by a sale
    assert broker.account().cash == pytest.approx(100_000 - 1_000 - 3_300 + 15 * 99)


def test_limit_day_orders_fill_at_the_close_or_expire(broker, world):
    world.set_time(at(D1, 15, 55))                          # after the MOC cutoff: still fine
    buy_ok = broker.submit(order("SPY", "buy", 10, type="limit", time_in_force="day",
                                 limit_price=100.05))
    buy_low = broker.submit(order("XLF", "buy", 10, type="limit", time_in_force="day",
                                  limit_price=49.99))
    assert buy_ok.status == "accepted" and buy_ok.limit_price == 100.05
    world.set_time(at(D1, 16))
    done = broker.get_order(buy_ok.client_order_id)
    assert (done.status, done.filled_qty, done.filled_avg_price) == ("filled", 10, 100.0)
    missed = broker.get_order(buy_low.client_order_id)
    assert (missed.status, missed.filled_qty, missed.filled_avg_price) == ("expired", 0, None)
    assert "XLF" not in broker.positions()

    world.set_time(at(D2, 15, 55))
    sell_ok = broker.submit(order("SPY", "sell", 10, day=D2, type="limit", time_in_force="day",
                                  limit_price=110.0))
    short_high = broker.submit(order("XLF", "sell", 10, day=D2, type="limit", time_in_force="day",
                                     limit_price=45.01))
    world.set_time(at(D2, 16))
    assert broker.get_order(sell_ok.client_order_id).filled_avg_price == 110.0
    assert broker.get_order(short_high.client_order_id).status == "expired"
    assert broker.positions() == {}


def test_market_day_orders_fill_at_once_at_the_quote(broker, world):
    world.set_time(at(D2, 11, 0))
    bought = broker.submit(order("SPY", "buy", 10, day=D2, kind="cat", time_in_force="day"))
    assert bought.status == "filled" and bought.filled_at == at(D2, 11, 0)
    assert bought.filled_avg_price == pytest.approx(110 * (1 + 1e-4))       # the ask
    sold = broker.submit(order("SPY", "sell", 10, day=D2, kind="cat", time_in_force="day"))
    assert sold.filled_avg_price == pytest.approx(110 * (1 - 1e-4))         # the bid
    assert broker.positions() == {}
    assert broker.account().cash == pytest.approx(100_000 - 10 * 110 * 2e-4)


def test_orders_the_broker_refuses():
    flags = {"XLF": Instrument("XLF", Group.SECTOR_ETF, tradable=True, shortable=False),
             "NEW": Instrument("NEW", Group.STOCK, tradable=False)}
    world = SimWorld(bars(), flags=flags)
    broker = SimBroker(world)
    world.set_time(at(D2, 15, 44))
    assert broker.asset_flags(["SPY", "XLF", "NOPE"])["SPY"].shortable is True
    assert broker.asset_flags(["NOPE"])["NOPE"].tradable is False

    with pytest.raises(BrokerRejected, match="not found"):
        broker.submit(order("NOPE", "buy", 1, day=D2))
    with pytest.raises(BrokerRejected, match="not tradable"):
        broker.submit(order("NEW", "buy", 1, day=D2))
    with pytest.raises(BrokerRejected, match="sold short") as caught:
        broker.submit(order("XLF", "sell", 1, day=D2))
    assert caught.value.reason == "asset XLF cannot be sold short"
    broker.submit(order("XLF", "buy", 5, day=D2))           # buying it is fine
    broker.submit(order("SPY", "sell", 3, day=D2))          # SPY is shortable by default

    world.inject_position("SPY", 10)
    with pytest.raises(BrokerRejected, match="insufficient qty"):   # would flip long to short
        broker.submit(OrderRequest("bk-20261209-flat-SPY-s", "SPY", "sell", 11))
    with pytest.raises(BrokerRejected, match="insufficient qty"):   # 3 already resting
        broker.submit(OrderRequest("bk-20261209-flat-SPY-s", "SPY", "sell", 8))
    broker.submit(OrderRequest("bk-20261209-flat-SPY-s", "SPY", "sell", 7))
    world.set_time(at(D2, 16))
    assert broker.positions() == {"XLF": broker.positions()["XLF"]}
    assert broker.positions()["XLF"].qty == 5


def test_reject_hooks_at_submission_and_at_the_close(broker, world):
    world.set_time(at(D1, 15, 44))
    world.reject_next("SPY", "insufficient buying power")
    with pytest.raises(BrokerRejected, match="insufficient buying power"):
        broker.submit(order("SPY", "buy", 10))
    assert broker.get_order("bk-20261208-close-SPY-b") is None
    retry = broker.submit(order("SPY", "buy", 10, kind="close-r1"))   # the hook fires once
    assert retry.status == "accepted"

    world.reject_next("XLF", "rejected by the exchange", at_close=True)
    late = broker.submit(order("XLF", "sell", 10))
    assert late.status == "accepted"
    world.set_time(at(D1, 16))
    late = broker.get_order(late.client_order_id)
    assert (late.status, late.reject_reason, late.filled_qty) == (
        "rejected", "rejected by the exchange", 0)
    assert list(broker.positions()) == ["SPY"]


def test_partial_fill_hook(broker, world):
    world.set_time(at(D1, 15, 44))
    world.partial_fill_next("SPY", 0.45)
    broker.submit(order("SPY", "buy", 10))
    broker.submit(order("XLF", "buy", 10))
    world.set_time(at(D1, 16))
    part = broker.get_order("bk-20261208-close-SPY-b")
    assert (part.status, part.filled_qty, part.filled_avg_price, part.qty) == (
        "expired", 4, 100.0, 10)
    assert part.is_terminal and broker.positions()["SPY"].qty == 4
    assert broker.get_order("bk-20261208-close-XLF-b").filled_qty == 10    # others unaffected
    assert broker.account().cash == 100_000 - 4 * 100 - 10 * 50

    world.set_time(at(D2, 11, 0))                           # an immediate order, then the close
    world.partial_fill_next("XLF", 0.5)
    now = broker.submit(order("XLF", "sell", 10, day=D2, kind="cat", time_in_force="day"))
    assert (now.status, now.filled_qty) == ("partially_filled", 5) and now.is_open
    world.set_time(at(D2, 16))
    assert broker.get_order(now.client_order_id).status == "expired"
    assert broker.positions()["XLF"].qty == 5


def test_inject_hooks_create_reconciliation_mismatches(broker, world):
    world.set_time(at(D2, 12, 0))
    before = broker.account().equity
    world.inject_position("SPY", -7)
    held = broker.positions()["SPY"]
    assert (held.qty, held.avg_entry_price) == (-7, 110.0)
    assert broker.account().equity == pytest.approx(before)        # no equity jump
    world.inject_position("SPY", 0)
    assert broker.positions() == {} and broker.account().cash == pytest.approx(100_000.0)
    with pytest.raises(ValueError):
        world.inject_position("NOPE", 1)

    foreign = world.inject_foreign_order("XLF", "buy", 100, limit_price=40.0)
    assert foreign.client_order_id == "manual-1" and foreign.is_open
    assert [item.client_order_id for item in broker.open_orders()] == ["manual-1"]
    with pytest.raises(ValueError, match="foreign"):
        broker.cancel("manual-1")
    world.set_time(at(D2, 16))
    assert broker.get_order("manual-1").status == "expired"        # it never fills
    assert broker.positions() == {}


def test_cancel(broker, world):
    world.set_time(at(D1, 15, 44))
    working = broker.submit(order("SPY", "buy", 10))
    broker.cancel(working.client_order_id)
    broker.cancel(working.client_order_id)                  # already finished: no-op
    broker.cancel("bk-unknown")
    assert broker.get_order(working.client_order_id).status == "canceled"
    world.set_time(at(D1, 16))
    assert broker.positions() == {} and broker.account().cash == 100_000.0


def test_a_symbol_without_a_bar_that_day_cancels_at_the_close(broker, world):
    world.set_time(at(D1, 15, 44))
    assert world.price("NEW") is None
    accepted = broker.submit(order("NEW", "buy", 5))        # known symbol, no print on day 1
    world.set_time(at(D1, 16))
    assert broker.get_order(accepted.client_order_id).status == "canceled"


def test_news_comes_from_the_supplied_items_and_respects_time():
    def item(hours_before: float, headline: str) -> NewsItem:
        return NewsItem("SPY", headline, at(D2, 15, 44) - timedelta(hours=hours_before))

    world = SimWorld(bars(), news={"SPY": [item(30, "old"), item(2, "recent"), item(1, "latest"),
                                           item(-1, "future")]})
    data = SimMarketData(world)
    world.set_time(at(D2, 15, 44))
    start, end = world.now - timedelta(hours=72), world.now + timedelta(hours=5)
    found = data.news(["SPY", "XLF"], start, end)
    assert list(found) == ["SPY"]
    assert [entry.headline for entry in found["SPY"]] == ["latest", "recent", "old"]
    assert [entry.headline for entry in data.news(["SPY"], start, end, limit_per_symbol=1)["SPY"]] \
        == ["latest"]
    assert data.news(["SPY"], world.now - timedelta(hours=1, minutes=30), end)["SPY"][0].headline \
        == "latest"
