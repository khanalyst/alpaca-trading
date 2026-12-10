"""Portfolio planning and fill allocation, including randomised invariants."""

from __future__ import annotations

import math
import random
from datetime import date

import pytest

from book.config import Caps, PortfolioConfig, PositionSizes, SleeveConfig
from book.models import (Action, Decision, EntryIntent, ExitIntent, Exposure, Group, Instrument,
                         Lot, OrderIntent, Side, SleeveOutput, SleeveSkip)
from book.portfolio import allocate_cross, allocate_fill, exposure, plan_book

TODAY = date(2026, 12, 10)
EQUITY = 100_000.0

INSTRUMENTS = {
    "SPY": Instrument("SPY", Group.INDEX_ETF, "", True, True, True),
    "QQQ": Instrument("QQQ", Group.INDEX_ETF, "", True, True, True),
    "IWM": Instrument("IWM", Group.INDEX_ETF, "", True, True, True),
    "DIA": Instrument("DIA", Group.INDEX_ETF, "", True, True, True),
    "XLF": Instrument("XLF", Group.SECTOR_ETF, "Financials", True, True, True),
    "XLE": Instrument("XLE", Group.SECTOR_ETF, "Energy", True, True, True),
    "XLK": Instrument("XLK", Group.SECTOR_ETF, "Information Technology", True, True, True),
    "JPM": Instrument("JPM", Group.STOCK, "Financials", True, True, True),
    "BAC": Instrument("BAC", Group.STOCK, "Financials", True, True, True),
    "GS": Instrument("GS", Group.STOCK, "Financials", True, True, True),
    "XOM": Instrument("XOM", Group.STOCK, "Energy", True, True, True),
}
PRICES = {symbol: 100.0 for symbol in INSTRUMENTS}
PORTFOLIO = PortfolioConfig()        # sizes 10/10/4/3%, caps as in config.yaml


def sleeve(name: str, *, priority: int = 100, multiplier: float = 1.0,
           side: Side = Side.LONG) -> SleeveConfig:
    return SleeveConfig(name, "dip_buy", side, tuple(Group), priority=priority,
                        size_multiplier=multiplier)


SLEEVES = {"a": sleeve("a", priority=10), "b": sleeve("b", priority=20),
           "s": sleeve("s", priority=30, side=Side.SHORT)}


def lot(sleeve_name: str, symbol: str, side: Side, qty: int, *, price: float = 100.0,
        n: int = 0) -> Lot:
    return Lot(f"L/{sleeve_name}/{symbol}/{side.value}/{n}", sleeve_name, symbol, side, qty,
               date(2026, 12, 1), price)


def enter(sleeve_name: str, symbol: str, side: Side = Side.LONG, strength: float = 1.0,
          reason: str = "setup") -> EntryIntent:
    return EntryIntent(sleeve_name, symbol, side, strength, reason, {"x": 1.0})


def leave(held: Lot, reason: str = "max_hold") -> ExitIntent:
    return ExitIntent(held.sleeve, held.lot_id, held.symbol, reason, {"y": 2.0})


def plan(outputs: dict[str, SleeveOutput], lots=(), **overrides):
    arguments = dict(session_date=TODAY, outputs=outputs, sleeves=SLEEVES, open_lots=list(lots),
                     prices=PRICES, instruments=INSTRUMENTS, equity=EQUITY, portfolio=PORTFOLIO)
    arguments.update(overrides)
    return plan_book(**arguments)


def only(result, action: Action) -> list[Decision]:
    return [item for item in result.decisions if item.action is action]


# --------------------------------------------------------------------------
# exposure
# --------------------------------------------------------------------------

def test_exposure_uses_reference_prices_and_falls_back_to_the_entry_price():
    lots = [lot("a", "SPY", Side.LONG, 100), lot("s", "XLF", Side.SHORT, 50, price=80.0),
            lot("a", "ZZZ", Side.LONG, 10, price=50.0)]
    out = exposure(lots, {"SPY": 110.0, "XLF": 90.0, "ZZZ": float("nan")}, 100_000.0)
    assert out.long == pytest.approx((100 * 110.0 + 10 * 50.0) / 100_000.0)
    assert out.short == pytest.approx(50 * 90.0 / 100_000.0)
    assert out.gross == pytest.approx(out.long + out.short)
    assert exposure([], {}, 100_000.0) == Exposure(0.0, 0.0)
    assert math.isnan(exposure(lots, PRICES, 0.0).long)


# --------------------------------------------------------------------------
# Exits and skips
# --------------------------------------------------------------------------

def test_exit_closes_the_whole_lot_and_is_never_blocked():
    held = lot("a", "SPY", Side.LONG, 120)
    short = lot("s", "XLF", Side.SHORT, 40)
    outputs = {"a": SleeveOutput(exits=(leave(held, "close_above_exit_sma"),)),
               "s": SleeveOutput(exits=(leave(short),))}
    result = plan(outputs, [held, short], entries_allowed=False, entries_block_reason="paused",
                  blocked_symbols={"SPY": "foreign_order", "XLF": "halted"},
                  spreads_bps={"SPY": 900.0}, max_spread_bps=30.0, buying_power=0.0,
                  prices={}, equity=-5.0,
                  portfolio=PortfolioConfig(caps=Caps(max_positions=1)))
    exits = only(result, Action.EXIT)
    assert [(d.sleeve, d.symbol, d.side, d.qty, d.reason, d.lot_id) for d in exits] == [
        ("a", "SPY", Side.LONG, 120, "close_above_exit_sma", held.lot_id),
        ("s", "XLF", Side.SHORT, 40, "max_hold", short.lot_id)]
    assert [(o.symbol, o.side, o.qty) for o in result.orders] == [
        ("SPY", "sell", 120), ("XLF", "buy", 40)]
    assert result.orders[0].parts == (exits[0],)
    # Without a reference price the entry price stands in and the sentence says so.
    assert exits[0].ref_price == 100.0 and "entry price" in exits[0].detail
    assert exits[0].signal == {"y": 2.0}


def test_exit_for_an_unknown_or_foreign_lot_is_dropped_without_stopping_other_exits():
    held = lot("a", "SPY", Side.LONG, 100)
    foreign = lot("b", "QQQ", Side.LONG, 100)
    outputs = {"a": SleeveOutput(exits=(
        leave(held), leave(held),                                     # duplicate intent
        ExitIntent("a", "missing", "IWM", "max_hold"),
        ExitIntent("a", foreign.lot_id, "QQQ", "max_hold")))}         # another sleeve's lot
    result = plan(outputs, [held, foreign])
    assert [d.lot_id for d in only(result, Action.EXIT)] == [held.lot_id]
    assert sorted(d.reason for d in only(result, Action.SKIP)) == ["lot_not_found"] * 2
    assert [(o.symbol, o.qty) for o in result.orders] == [("SPY", 100)]


def test_sleeve_skips_become_skip_decisions_with_their_reason():
    outputs = {"a": SleeveSkipOutput("a", "SPY", Side.LONG, "event_gap_filter")}
    (decision,) = plan(outputs).decisions
    assert (decision.action, decision.qty, decision.reason) == (Action.SKIP, 0,
                                                                "event_gap_filter")
    assert decision.ref_price == 100.0 and "event_gap_filter" in decision.detail
    assert plan(outputs).orders == ()


def SleeveSkipOutput(name: str, symbol: str, side: Side, reason: str) -> SleeveOutput:
    return SleeveOutput(skips=(SleeveSkip(name, symbol, side, reason, {"z": 3.0}),))


# --------------------------------------------------------------------------
# Entries
# --------------------------------------------------------------------------

def test_entry_is_sized_from_equity_group_size_and_multiplier():
    sleeves = {**SLEEVES, "half": sleeve("half", multiplier=0.5)}
    outputs = {"a": SleeveOutput(entries=(enter("a", "SPY"), enter("a", "JPM"),
                                          enter("a", "XLF"))),
               "s": SleeveOutput(entries=(enter("s", "XOM", Side.SHORT),)),
               "half": SleeveOutput(entries=(enter("half", "QQQ"),))}
    prices = {**PRICES, "SPY": 333.0, "QQQ": 99.0}
    result = plan(outputs, sleeves=sleeves, prices=prices)
    qty = {d.symbol: (d.action, d.qty) for d in result.decisions}
    assert qty == {"SPY": (Action.ENTER_LONG, 30),      # floor(10,000 / 333)
                   "XLF": (Action.ENTER_LONG, 100),     # 10% of equity
                   "JPM": (Action.ENTER_LONG, 40),      # 4%
                   "XOM": (Action.ENTER_SHORT, 30),     # 3%
                   "QQQ": (Action.ENTER_LONG, 50)}      # floor(5,000 / 99)
    assert {(o.symbol, o.side, o.qty) for o in result.orders} == {
        ("SPY", "buy", 30), ("XLF", "buy", 100), ("JPM", "buy", 40), ("XOM", "sell", 30),
        ("QQQ", "buy", 50)}
    spy = next(d for d in result.decisions if d.symbol == "SPY")
    assert spy.reason == "setup" and spy.strength == 1.0 and spy.signal == {"x": 1.0}
    assert spy.detail.startswith("Enter long 30 SPY at about 333.00")
    assert result.exposure_before == Exposure(0.0, 0.0)
    assert result.exposure_after.long == pytest.approx(
        (30 * 333 + 100 * 100 + 40 * 100 + 50 * 99) / EQUITY)
    assert result.exposure_after.short == pytest.approx(0.03)


def test_entries_are_funded_by_priority_then_strength_then_symbol():
    # Index ETF cap 30% and 10% positions: three fit, the fourth does not.
    outputs = {"b": SleeveOutput(entries=(enter("b", "DIA", strength=99.0),)),
               "a": SleeveOutput(entries=(enter("a", "SPY", strength=1.0),
                                          enter("a", "QQQ", strength=5.0),
                                          enter("a", "IWM", strength=1.0)))}
    result = plan(outputs)
    assert [(d.symbol, d.action) for d in result.decisions] == [
        ("QQQ", Action.ENTER_LONG), ("IWM", Action.ENTER_LONG), ("SPY", Action.ENTER_LONG),
        ("DIA", Action.SKIP)]
    assert result.decisions[-1].reason == "cap_index_etf"
    assert result.decisions[-1].detail == (
        "Skipped: adding DIA would take index ETF exposure to 40.0% against a 30.0% cap.")


SKIP_CASES = [
    # overrides for plan(), lots, entry, expected reason
    ({"entries_allowed": False, "entries_block_reason": "daily_loss_stop"}, [],
     enter("a", "SPY"), "entries_blocked:daily_loss_stop"),
    ({"blocked_symbols": {"SPY": "foreign_order"}}, [], enter("a", "SPY"),
     "symbol_blocked:foreign_order"),
    ({}, [], enter("a", "NOPE"), "symbol_blocked:not_in_universe"),
    ({}, [], enter("ghost", "SPY"), "unknown_sleeve"),
    ({"prices": {}}, [], enter("a", "SPY"), "no_price"),
    ({"prices": {"SPY": 0.0}}, [], enter("a", "SPY"), "no_price"),
    ({"prices": {"SPY": float("nan")}}, [], enter("a", "SPY"), "no_price"),
    ({"spreads_bps": {"SPY": 30.1}, "max_spread_bps": 30.0}, [], enter("a", "SPY"),
     "spread_too_wide"),
    ({"spreads_bps": {"SPY": float("nan")}, "max_spread_bps": 30.0}, [], enter("a", "SPY"),
     "spread_too_wide"),
    ({}, [lot("a", "SPY", Side.LONG, 10)], enter("a", "SPY"), "already_held"),
    ({}, [lot("b", "SPY", Side.LONG, 10)], enter("s", "SPY", Side.SHORT), "opposite_position"),
    ({}, [lot("s", "SPY", Side.SHORT, 10)], enter("a", "SPY"), "opposite_position"),
    ({"equity": 1_900.0}, [], enter("a", "SPY"), "below_min_notional"),    # 1 share = 100 < 200
    ({"prices": {"SPY": 20_000.0}}, [], enter("a", "SPY"), "below_min_notional"),   # 0 shares
    ({"equity": 0.0}, [], enter("a", "SPY"), "below_min_notional"),
    ({}, [lot("b", "SPY", Side.LONG, 80)], enter("a", "SPY"), "cap_per_symbol"),
    ({}, [lot("b", "QQQ", Side.LONG, 120), lot("b", "IWM", Side.LONG, 140)],
     enter("a", "SPY"), "cap_index_etf"),
    ({}, [lot("b", "XLE", Side.LONG, 120), lot("b", "XLK", Side.LONG, 120),
          lot("s", "XLK", Side.LONG, 120, n=1)], enter("a", "XLF"), "cap_sector_etf"),
    ({}, [lot("b", "BAC", Side.LONG, 70), lot("b", "GS", Side.LONG, 70)], enter("a", "JPM"),
     "cap_stock_sector"),
    ({"portfolio": PortfolioConfig(caps=Caps(long_gross=0.12))},
     [lot("b", "XLE", Side.LONG, 100)], enter("a", "SPY"), "cap_long_gross"),
    ({"portfolio": PortfolioConfig(caps=Caps(short_gross=0.12))},
     [lot("s", "XLE", Side.SHORT, 100, n=1)], enter("s", "SPY", Side.SHORT), "cap_short_gross"),
    ({"portfolio": PortfolioConfig(caps=Caps(gross=0.12))},
     [lot("s", "XLE", Side.SHORT, 100, n=1)], enter("a", "SPY"), "cap_gross"),
    ({"portfolio": PortfolioConfig(caps=Caps(max_positions=1))},
     [lot("b", "XLE", Side.LONG, 10)], enter("a", "SPY"), "cap_max_positions"),
    ({"buying_power": 9_999.0}, [], enter("a", "SPY"), "insufficient_buying_power"),
]


@pytest.mark.parametrize("overrides, lots, intent, reason", SKIP_CASES)
def test_entry_skip_reasons(overrides, lots, intent, reason):
    result = plan({intent.sleeve: SleeveOutput(entries=(intent,))}, lots, **overrides)
    (decision,) = result.decisions
    assert (decision.action, decision.qty, decision.reason) == (Action.SKIP, 0, reason)
    assert decision.detail.startswith("Skipped: ") and decision.detail.endswith(".")
    assert decision.side is intent.side and decision.strength == intent.strength
    assert result.orders == ()


def test_checks_run_in_the_documented_order():
    held = lot("a", "SPY", Side.LONG, 500)
    intent = enter("a", "SPY")
    stages = [
        ({"entries_allowed": False, "entries_block_reason": "paused"}, "entries_blocked:paused"),
        ({"blocked_symbols": {"SPY": "halted"}}, "symbol_blocked:halted"),
        ({"prices": {}}, "no_price"),
        ({"spreads_bps": {"SPY": 99.0}, "max_spread_bps": 30.0}, "spread_too_wide"),
        ({}, "already_held"),
    ]
    overrides: dict = {"buying_power": 0.0}
    for extra, _ in reversed(stages):
        overrides.update(extra)
    for extra, reason in stages:
        result = plan({"a": SleeveOutput(entries=(intent,))}, [held], **overrides)
        assert result.decisions[0].reason == reason
        for key in extra:
            overrides.pop(key)


def test_cap_shrinks_the_entry_when_at_least_half_the_target_fits():
    # Index ETF cap 30%; 24% is in use, so 6% (60 shares) of the 100-share target fits.
    lots = [lot("b", "QQQ", Side.LONG, 120), lot("b", "IWM", Side.LONG, 120)]
    result = plan({"a": SleeveOutput(entries=(enter("a", "SPY"),))}, lots)
    (decision,) = result.decisions
    assert (decision.action, decision.qty, decision.reason) == (Action.ENTER_LONG, 60, "setup")
    assert "reduced from 100 shares to fit index ETF exposure" in decision.detail
    assert result.exposure_after.long == pytest.approx(0.30)
    # 25.1% in use leaves 49 shares: less than half the target, so the entry is skipped.
    lots = [lot("b", "QQQ", Side.LONG, 120), lot("b", "IWM", Side.LONG, 131)]
    (decision,) = plan({"a": SleeveOutput(entries=(enter("a", "SPY"),))}, lots).decisions
    assert (decision.action, decision.reason) == (Action.SKIP, "cap_index_etf")
    # Exactly half fits: accepted at 50 shares.
    lots = [lot("b", "QQQ", Side.LONG, 120), lot("b", "IWM", Side.LONG, 130)]
    (decision,) = plan({"a": SleeveOutput(entries=(enter("a", "SPY"),))}, lots).decisions
    assert (decision.action, decision.qty) == (Action.ENTER_LONG, 50)


def test_caps_are_measured_after_todays_exits_and_free_room_for_entries():
    full = [lot("b", "QQQ", Side.LONG, 100), lot("b", "IWM", Side.LONG, 100),
            lot("b", "DIA", Side.LONG, 100)]
    blocked = plan({"a": SleeveOutput(entries=(enter("a", "SPY"),))}, full)
    assert blocked.decisions[0].reason == "cap_index_etf"
    freed = plan({"a": SleeveOutput(entries=(enter("a", "SPY"),)),
                  "b": SleeveOutput(exits=(leave(full[2]),))}, full)
    assert [(d.symbol, d.action, d.qty) for d in freed.decisions] == [
        ("DIA", Action.EXIT, 100), ("SPY", Action.ENTER_LONG, 100)]
    assert freed.exposure_before.long == pytest.approx(0.30)
    assert freed.exposure_after.long == pytest.approx(0.30)


def test_second_sleeve_may_add_to_a_symbol_in_the_same_direction_up_to_the_symbol_cap():
    held = lot("b", "SPY", Side.LONG, 60)
    (decision,) = plan({"a": SleeveOutput(entries=(enter("a", "SPY"),))}, [held]).decisions
    assert (decision.action, decision.qty) == (Action.ENTER_LONG, 60)      # 12% per-symbol cap
    assert "exposure to SPY" in decision.detail


def test_opposite_entries_in_one_plan_and_duplicates_are_refused():
    outputs = {"a": SleeveOutput(entries=(enter("a", "XLF"), enter("a", "XLF"))),
               "s": SleeveOutput(entries=(enter("s", "XLF", Side.SHORT),))}
    result = plan(outputs)
    assert [(d.sleeve, d.action, d.reason) for d in result.decisions] == [
        ("a", Action.ENTER_LONG, "setup"), ("a", Action.SKIP, "already_held"),
        ("s", Action.SKIP, "opposite_position")]


def test_opposite_entry_is_refused_even_when_the_other_lot_exits_today():
    held = lot("a", "SPY", Side.LONG, 100)
    outputs = {"a": SleeveOutput(exits=(leave(held),)),
               "s": SleeveOutput(entries=(enter("s", "SPY", Side.SHORT),))}
    result = plan(outputs, [held])
    assert [d.reason for d in result.decisions] == ["max_hold", "opposite_position"]
    assert [(o.side, o.qty) for o in result.orders] == [("sell", 100)]


def test_buying_power_is_consumed_by_accepted_entries():
    outputs = {"a": SleeveOutput(entries=(enter("a", "SPY", strength=2.0),
                                          enter("a", "XLF", strength=1.0)))}
    result = plan(outputs, buying_power=15_000.0)
    assert [(d.symbol, d.action, d.reason) for d in result.decisions] == [
        ("SPY", Action.ENTER_LONG, "setup"), ("XLF", Action.SKIP, "insufficient_buying_power")]


# --------------------------------------------------------------------------
# Netting
# --------------------------------------------------------------------------

def test_exit_and_entry_in_one_symbol_net_into_one_order():
    held = lot("b", "SPY", Side.LONG, 100)
    outputs = {"b": SleeveOutput(exits=(leave(held),)),
               "a": SleeveOutput(entries=(enter("a", "SPY"),))}
    smaller = plan(outputs, [held], prices={**PRICES, "SPY": 125.0})     # entry of 80 shares
    (order,) = smaller.orders
    assert (order.symbol, order.side, order.qty, order.ref_price) == ("SPY", "sell", 20, 125.0)
    assert [d.action for d in order.parts] == [Action.EXIT, Action.ENTER_LONG]
    small = lot("b", "SPY", Side.LONG, 30)                               # entry of 100 shares
    larger = plan({"b": SleeveOutput(exits=(leave(small),)), "a": outputs["a"]}, [small])
    assert [(o.side, o.qty) for o in larger.orders] == [("buy", 70)]


def test_symbol_that_nets_to_zero_has_decisions_but_no_order():
    held = lot("b", "SPY", Side.LONG, 100)
    outputs = {"b": SleeveOutput(exits=(leave(held),)),
               "a": SleeveOutput(entries=(enter("a", "SPY"),))}
    result = plan(outputs, [held])
    assert result.orders == ()
    assert [(d.action, d.qty) for d in result.decisions] == [
        (Action.EXIT, 100), (Action.ENTER_LONG, 100)]
    allocations = allocate_cross(result.decisions, 101.5)
    assert [(a.decision.action, a.qty, a.price) for a in allocations] == [
        (Action.EXIT, 100, 101.5), (Action.ENTER_LONG, 100, 101.5)]


def test_allocate_cross_refuses_decisions_that_do_not_net_to_zero():
    result = plan({"a": SleeveOutput(entries=(enter("a", "SPY"),))})
    with pytest.raises(ValueError):
        allocate_cross(result.decisions, 100.0)
    assert allocate_cross([], 100.0) == []


# --------------------------------------------------------------------------
# allocate_fill
# --------------------------------------------------------------------------

def decision(action: Action, qty: int, side: Side = Side.LONG, name: str = "a") -> Decision:
    return Decision(name, "SPY", action, side, qty, 100.0, "r")


def test_allocate_fill_entries_only_in_plan_order_with_a_partial_fill():
    first, second = decision(Action.ENTER_LONG, 60, name="a"), decision(Action.ENTER_LONG, 40,
                                                                      name="b")
    order = OrderIntent("SPY", "buy", 100, 100.0, (first, second))
    out = allocate_fill(order, 75, 101.0, 100.5)
    assert [(a.decision, a.qty, a.price) for a in out] == [(first, 60, 101.0),
                                                           (second, 15, 101.0)]
    assert allocate_fill(order, 0, 101.0, 100.5) == []
    assert [a.qty for a in allocate_fill(order, 100, 101.0, 100.5)] == [60, 40]


def test_allocate_fill_exits_only():
    first, second = decision(Action.EXIT, 30), decision(Action.EXIT, 50, name="b")
    order = OrderIntent("SPY", "sell", 80, 100.0, (first, second))
    out = allocate_fill(order, 40, 99.0, 99.5)
    assert [(a.decision, a.qty, a.price) for a in out] == [(first, 30, 99.0), (second, 10, 99.0)]


def test_allocate_fill_crosses_the_overlap_at_the_close_and_fills_the_rest():
    # Exit of a 100-share long lot against entries of 60: the order sells 40.
    leaving = decision(Action.EXIT, 100, name="b")
    joining = decision(Action.ENTER_LONG, 60, name="a")
    order = OrderIntent("SPY", "sell", 40, 100.0, (leaving, joining))
    out = allocate_fill(order, 40, 99.0, 100.0)
    assert [(a.decision, a.qty) for a in out] == [(leaving, 100), (joining, 60)]
    assert out[1].price == 100.0                                   # crossed at the close
    assert out[0].price == pytest.approx((60 * 100.0 + 40 * 99.0) / 100)
    # Nothing filled at the broker: the cross still happens, the rest stays open.
    out = allocate_fill(order, 0, 99.0, 100.0)
    assert [(a.decision, a.qty, a.price) for a in out] == [(leaving, 60, 100.0),
                                                           (joining, 60, 100.0)]


def test_allocate_fill_cross_with_the_entry_as_the_larger_side_and_a_short_book():
    covering = decision(Action.EXIT, 30, Side.SHORT, name="b")      # buy 30
    shorting = decision(Action.ENTER_SHORT, 50, Side.SHORT, name="s")   # sell 50
    order = OrderIntent("SPY", "sell", 20, 100.0, (covering, shorting))
    out = allocate_fill(order, 10, 99.0, 100.0)
    assert [(a.decision, a.qty) for a in out] == [(covering, 30), (shorting, 40)]
    assert out[1].price == pytest.approx((30 * 100.0 + 10 * 99.0) / 40)


def test_allocate_fill_rejects_impossible_inputs():
    order = OrderIntent("SPY", "buy", 100, 100.0, (decision(Action.ENTER_LONG, 100),))
    for filled in (-1, 101):
        with pytest.raises(ValueError):
            allocate_fill(order, filled, 100.0, 100.0)
    broken = OrderIntent("SPY", "buy", 90, 100.0, (decision(Action.ENTER_LONG, 100),))
    with pytest.raises(ValueError):
        allocate_fill(broken, 10, 100.0, 100.0)


def signed(item: Decision, qty: int) -> int:
    if item.action is Action.EXIT:
        return -item.side.sign * qty
    return qty if item.action is Action.ENTER_LONG else -qty


def test_allocate_fill_invariants_on_random_orders():
    rng = random.Random(5)
    for _ in range(2000):
        book_side = rng.choice([Side.LONG, Side.SHORT])
        enter_action = Action.ENTER_LONG if book_side is Side.LONG else Action.ENTER_SHORT
        parts = [decision(Action.EXIT, rng.randint(1, 200), book_side, name=f"x{i}")
                 for i in range(rng.randint(0, 3))]
        parts += [decision(enter_action, rng.randint(1, 200), book_side, name=f"e{i}")
                  for i in range(rng.randint(0, 3))]
        rng.shuffle(parts)
        net = sum(signed(item, item.qty) for item in parts)
        if net == 0:
            continue
        order = OrderIntent("SPY", "buy" if net > 0 else "sell", abs(net), 100.0, tuple(parts))
        filled = rng.choice([0, order.qty, rng.randint(0, order.qty)])
        fill_price, cross_price = rng.uniform(90, 110), rng.uniform(90, 110)
        out = allocate_fill(order, filled, fill_price, cross_price)
        sign = 1 if net > 0 else -1
        # Signed allocated quantity equals the signed fill: the cross cancels itself.
        assert sum(signed(a.decision, a.qty) for a in out) == sign * filled
        assert len({id(a.decision) for a in out}) == len(out)
        assert all(0 < a.qty <= a.decision.qty for a in out)
        smaller = [item for item in parts if signed(item, item.qty) * sign < 0]
        crossed = sum(item.qty for item in smaller)
        by_decision = {id(a.decision): a for a in out}
        for item in smaller:                      # the smaller side is crossed in full
            assert by_decision[id(item)].qty == item.qty
            assert by_decision[id(item)].price == cross_price
        larger = [a for a in out if signed(a.decision, a.qty) * sign > 0]
        assert sum(a.qty for a in larger) == crossed + filled
        assert sum(a.qty * a.price for a in larger) == pytest.approx(
            crossed * cross_price + filled * fill_price)
        # Plan order: an earlier decision of the larger side is filled first.
        short_of = [a.decision.qty - a.qty for a in larger]
        assert all(gap == 0 for gap in short_of[:-1])


# --------------------------------------------------------------------------
# Randomised plan invariants
# --------------------------------------------------------------------------

def random_case(rng: random.Random) -> dict:
    symbols = list(INSTRUMENTS)
    prices = {symbol: rng.choice([12.5, 40.0, 100.0, 333.0, 910.0]) for symbol in symbols}
    if rng.random() < 0.3:
        prices.pop(rng.choice(symbols))
    names = ["a", "b", "c", "s"]
    sleeves = {name: SleeveConfig(name, "dip_buy", Side.LONG, tuple(Group),
                                  priority=rng.choice([10, 20, 20, 30]),
                                  size_multiplier=rng.choice([1.0, 0.5, 0.25]))
               for name in names}
    equity = rng.choice([25_000.0, 100_000.0, 1_000_000.0])
    lots, direction = [], {}
    for index in range(rng.randint(0, 10)):
        symbol = rng.choice(symbols)
        side = direction.setdefault(symbol, rng.choice([Side.LONG, Side.SHORT]))
        name = rng.choice(names)
        if any(item.sleeve == name and item.symbol == symbol for item in lots):
            continue
        qty = max(1, int(equity * rng.uniform(0.005, 0.12) / prices.get(symbol, 100.0)))
        lots.append(lot(name, symbol, side, qty, n=index))
    outputs = {}
    for name in names:
        exits = tuple(leave(item) for item in lots if item.sleeve == name and rng.random() < 0.4)
        entries = tuple(enter(name, symbol, rng.choice([Side.LONG, Side.SHORT]),
                              strength=rng.choice([0.5, 1.0, 1.0, 2.5]))
                        for symbol in rng.sample(symbols, rng.randint(0, 6)))
        skips = tuple(SleeveSkip(name, symbol, Side.LONG, "short_history")
                      for symbol in rng.sample(symbols, rng.randint(0, 2)))
        outputs[name] = SleeveOutput(entries, exits, skips)
    caps = Caps(index_etf_gross=rng.choice([0.2, 0.3]), sector_etf_gross=rng.choice([0.2, 0.4]),
                per_stock_sector_gross=rng.choice([0.05, 0.15]),
                per_symbol_gross=rng.choice([0.06, 0.12]), long_gross=rng.choice([0.3, 0.6]),
                short_gross=rng.choice([0.1, 0.3]), gross=rng.choice([0.4, 0.8]),
                max_positions=rng.choice([3, 6, 40]))
    return dict(
        session_date=TODAY, outputs=outputs, sleeves=sleeves, open_lots=lots, prices=prices,
        instruments=INSTRUMENTS, equity=equity,
        portfolio=PortfolioConfig(sizes=PositionSizes(), caps=caps),
        entries_allowed=rng.random() > 0.1, entries_block_reason="paused",
        blocked_symbols={rng.choice(symbols): "halted"} if rng.random() < 0.3 else None,
        spreads_bps={symbol: rng.choice([2.0, 50.0]) for symbol in rng.sample(symbols, 3)},
        max_spread_bps=30.0,
        buying_power=rng.choice([None, None, equity * 0.2]))


def shuffled(case: dict, rng: random.Random) -> dict:
    def mix(mapping):
        keys = list(mapping)
        rng.shuffle(keys)
        return {key: mapping[key] for key in keys}

    outputs = {name: SleeveOutput(tuple(rng.sample(out.entries, len(out.entries))),
                                  tuple(rng.sample(out.exits, len(out.exits))),
                                  tuple(rng.sample(out.skips, len(out.skips))))
               for name, out in mix(case["outputs"]).items()}
    return {**case, "outputs": outputs, "sleeves": mix(case["sleeves"]),
            "open_lots": rng.sample(case["open_lots"], len(case["open_lots"])),
            "prices": mix(case["prices"]), "instruments": mix(case["instruments"])}


def check_caps(case: dict, result) -> None:
    """Every cap an accepted entry counts against holds once the plan is applied."""
    equity, caps = case["equity"], case["portfolio"].caps
    prices = case["prices"]
    leaving = {d.lot_id for d in result.decisions if d.action is Action.EXIT}
    book = [(item.symbol, item.side, item.qty * prices.get(item.symbol, item.entry_price))
            for item in case["open_lots"] if item.lot_id not in leaving]
    entered = [d for d in result.decisions
               if d.action in (Action.ENTER_LONG, Action.ENTER_SHORT)]
    book += [(d.symbol, d.side, d.qty * d.ref_price) for d in entered]
    limit = lambda cap: cap * equity * (1 + 1e-6)      # noqa: E731

    def total(keep) -> float:
        return sum(value for symbol, side, value in book if keep(symbol, side))

    for d in entered:
        item = INSTRUMENTS[d.symbol]
        assert total(lambda s, _: s == d.symbol) <= limit(caps.per_symbol_gross)
        if item.group is Group.STOCK:
            assert total(lambda s, _: INSTRUMENTS[s].group is Group.STOCK
                         and INSTRUMENTS[s].sector == item.sector) <= limit(
                caps.per_stock_sector_gross)
        else:
            cap = (caps.index_etf_gross if item.group is Group.INDEX_ETF
                   else caps.sector_etf_gross)
            assert total(lambda s, _: INSTRUMENTS[s].group is item.group) <= limit(cap)
        side_cap = caps.long_gross if d.side is Side.LONG else caps.short_gross
        assert total(lambda _, side: side is d.side) <= limit(side_cap)
        assert total(lambda *_: True) <= limit(caps.gross)
    held_before = {item.symbol for item in case["open_lots"] if item.lot_id not in leaving}
    if any(d.symbol not in held_before for d in entered):
        assert len({symbol for symbol, _, _ in book}) <= caps.max_positions
    after = result.exposure_after
    assert after.long == pytest.approx(total(lambda _, side: side is Side.LONG) / equity)
    assert after.short == pytest.approx(total(lambda _, side: side is Side.SHORT) / equity)


def test_plan_invariants_on_random_books():
    rng = random.Random(2026)
    entered = skipped = crossed = 0
    for _ in range(600):
        case = random_case(rng)
        result = plan_book(**case)
        lots = {item.lot_id: item for item in case["open_lots"]}

        # Exits are never blocked: one EXIT decision per exit intent, for the whole lot.
        wanted = {intent.lot_id for out in case["outputs"].values() for intent in out.exits}
        exits = [d for d in result.decisions if d.action is Action.EXIT]
        assert {d.lot_id for d in exits} == wanted and len(exits) == len(wanted)
        assert all(d.qty == lots[d.lot_id].qty and d.side is lots[d.lot_id].side for d in exits)

        # Every intent produced exactly one decision.
        intents = sum(len(out.entries) + len(out.skips) for out in case["outputs"].values())
        assert len(result.decisions) == len(exits) + intents
        assert all(d.detail for d in result.decisions)
        assert all((d.qty == 0) == (d.action is Action.SKIP) for d in result.decisions)

        # Orders: one per symbol, the net of its decisions, never through zero.
        net_before: dict[str, int] = {}
        for item in case["open_lots"]:
            net_before[item.symbol] = net_before.get(item.symbol, 0) + item.signed_qty
        assert len({o.symbol for o in result.orders}) == len(result.orders)
        active = [d for d in result.decisions if d.action is not Action.SKIP]
        for symbol in {d.symbol for d in active}:
            parts = tuple(d for d in active if d.symbol == symbol)
            net = sum(signed(d, d.qty) for d in parts)
            orders = [o for o in result.orders if o.symbol == symbol]
            if net == 0:
                assert orders == []
                crossed += 1
                continue
            (order,) = orders
            assert order.parts == parts and order.qty == abs(net) > 0
            assert order.side == ("buy" if net > 0 else "sell")
            before = net_before.get(symbol, 0)
            assert before * (before + net) >= 0, "an order crossed through zero"
        assert all(any(d.symbol == o.symbol for d in active) for o in result.orders)

        check_caps(case, result)
        for d in result.decisions:
            if d.action in (Action.ENTER_LONG, Action.ENTER_SHORT):
                entered += 1
                config = case["sleeves"][d.sleeve]
                item = INSTRUMENTS[d.symbol]
                sizes = case["portfolio"].sizes
                size = (sizes.index_etf if item.group is Group.INDEX_ETF else
                        sizes.sector_etf if item.group is Group.SECTOR_ETF else
                        sizes.stock_long if d.side is Side.LONG else sizes.stock_short)
                target = math.floor(case["equity"] * size * config.size_multiplier / d.ref_price)
                assert target / 2 <= d.qty <= target
                assert d.qty * d.ref_price >= case["portfolio"].min_order_notional
            elif d.action is Action.SKIP:
                skipped += 1

        # The plan does not depend on the order of its inputs.
        assert plan_book(**shuffled(case, rng)) == result
    assert entered > 300 and skipped > 300 and crossed > 0
