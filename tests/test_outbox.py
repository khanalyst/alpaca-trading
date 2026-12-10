"""Outbox packets: checked field by field against section 8 of the build
contract, which is the whole interface between the trader and the analyst."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from book import outbox, runner
from book.models import NewsItem
from book.sim import SimMarketData
from tests.test_execution import Env, at, scenario_bars, scenario_days

A, B, C, D = scenario_days(scenario_bars())

NUM = (int, float)
OPT_NUM = (int, float, type(None))
OPT_STR = (str, type(None))
ACCOUNT = {"equity": NUM, "cash": NUM, "last_equity": NUM}
SIDES = {"long": NUM, "short": NUM}

DECISION_SCHEMA = {
    "schema": int, "kind": str, "session_date": str, "generated_at": str, "run_id": str,
    "config_fingerprint": str, "code_version": str, "risk_mode": str, "account": ACCOUNT,
    "exposure_before": SIDES, "exposure_after": SIDES,
    "sleeves": [{"name": str, "kind": str, "side": str, "status": str, "size_multiplier": NUM}],
    "decisions": [{"decision_id": str, "sleeve": str, "symbol": str, "group": str, "sector": str,
                   "action": str, "side": str, "qty": int, "ref_price": NUM, "reason": str,
                   "detail": str, "strength": NUM, "signal": dict, "lot_id": OPT_STR,
                   "client_order_id": OPT_STR, "bid": OPT_NUM, "ask": OPT_NUM,
                   "spread_bps": OPT_NUM}],
    "orders": [{"client_order_id": str, "symbol": str, "side": str, "qty": int, "type": str,
                "time_in_force": str, "limit_price": OPT_NUM, "ref_price": NUM, "status": str}],
    "news": dict,
}
NEWS_ITEM = {"headline": str, "summary": str, "source": str, "created_at": str, "url": str}
LOT = {"lot_id": str, "sleeve": str, "symbol": str, "side": str, "qty": int, "entry_date": str,
       "entry_price": NUM}
CLOSE_SCHEMA = {
    "schema": int, "kind": str, "session_date": str, "generated_at": str, "run_id": str,
    "risk_mode": str, "account": ACCOUNT, "exposure": SIDES,
    "orders": [{"client_order_id": str, "symbol": str, "side": str, "qty": int,
                "filled_qty": int, "filled_avg_price": OPT_NUM, "status": str, "ref_price": NUM,
                "official_close": OPT_NUM, "slippage_bps_vs_ref": OPT_NUM,
                "slippage_bps_vs_close": OPT_NUM, "reject_reason": str}],
    "opened_lots": [LOT],
    "closed_lots": [{**LOT, "exit_date": str, "exit_price": NUM, "exit_reason": str,
                     "holding_days": int, "pnl": NUM, "pnl_bps": NUM, "benchmark_bps": OPT_NUM,
                     "excess_bps": OPT_NUM}],
    "open_lots": [{**LOT, "last_price": NUM, "unrealised_bps": NUM}],
    "events": [{"ts": str, "level": str, "kind": str, "message": str}],
    "reconciliation": {"ok": bool, "mismatches": [{"symbol": str, "journal_qty": int,
                                                   "broker_qty": int}]},
    "schedule": {"sessions_expected": int, "close_runs_completed": int, "missed_sessions": [str]},
    "equity_tail": [{"session_date": str, "equity": NUM}],
}


def check(value: Any, spec: Any, where: str = "packet") -> None:
    """Every key present, none extra, and every value of the stated type."""
    if isinstance(spec, dict):
        assert isinstance(value, dict), f"{where} is not an object"
        assert set(value) == set(spec), f"{where}: keys {sorted(set(value) ^ set(spec))} differ"
        for key, inner in spec.items():
            check(value[key], inner, f"{where}.{key}")
    elif isinstance(spec, list):
        assert isinstance(value, list), f"{where} is not a list"
        for number, item in enumerate(value):
            check(item, spec[0], f"{where}[{number}]")
    else:
        number_wanted = spec in (NUM, OPT_NUM, int)
        assert isinstance(value, spec) and not (number_wanted and isinstance(value, bool)), (
            f"{where} = {value!r} is not {spec}")


def load(env: Env, day, kind: str) -> dict:
    path = outbox.packet_path(env.store, day, kind)
    return json.loads(path.read_text(encoding="utf-8"))


def news_item(symbol: str, when: datetime, headline: str = "") -> NewsItem:
    return NewsItem(symbol, headline or f"{symbol} at {when:%d %H:%M}", when, source="wire",
                    summary="s", url="https://example.invalid/n")


class LeakyNews(SimMarketData):
    """Returns whatever it holds, ignoring the window, to test the packet's own filter."""

    def news(self, symbols, start, end, limit_per_symbol=5):
        return {symbol: list(self.world.news.get(symbol, ())) for symbol in symbols}


@pytest.fixture
def env(tmp_path) -> Env:
    decided = at(B, 15, 44)
    news = {
        "XLF": [news_item("XLF", decided - timedelta(hours=hours)) for hours in range(1, 9)]
        + [news_item("XLF", decided - timedelta(hours=73), "too old"),
           news_item("XLF", decided + timedelta(minutes=1), "from the future")],
        "SPY": [news_item("SPY", decided - timedelta(hours=2))],
        "JPM": [news_item("JPM", decided - timedelta(hours=2))],
    }
    built = Env.build(tmp_path, scenario_bars(), news=news)
    built.data = LeakyNews(built.world)
    yield built
    built.store.close()


def run(env: Env, day, *, do_close: bool = True) -> None:
    if do_close:
        runner.run_close(env.go(day, 15, 44), **env.deps())
    runner.run_reconcile(env.go(day, 16, 20), **env.deps())


def test_decision_packet_matches_the_contract(env):
    run(env, A)
    run(env, B)
    for day in (A, B):
        check(load(env, day, "decision"), DECISION_SCHEMA)
    packet = load(env, B, "decision")
    assert (packet["schema"], packet["kind"], packet["session_date"]) == (1, "decision",
                                                                         B.isoformat())
    assert packet["generated_at"] == "2025-11-27T20:44:00+00:00"
    assert packet["run_id"] == "close-2025-11-27" and packet["risk_mode"] == "running"
    assert packet["config_fingerprint"] == env.config.fingerprint()
    assert [item["name"] for item in packet["sleeves"]] == [
        "etf_dip_buy", "index_weak_close", "index_rally_fade", "stock_dip_buy"]
    by_id = {item["decision_id"]: item for item in packet["decisions"]}
    entry = by_id["2025-11-27/etf_dip_buy/XLF/enter_long"]
    assert (entry["group"], entry["sector"], entry["qty"], entry["lot_id"]) == (
        "sector_etf", "Financials", 204, None)
    assert entry["client_order_id"] == "bk-20251127-close-XLF-b"
    assert entry["bid"] < entry["ref_price"] < entry["ask"] and entry["spread_bps"] > 0
    assert "rsi" in entry["signal"] and entry["detail"].startswith("Enter long 204 XLF")
    skip = by_id["2025-11-27/etf_dip_buy/SPY/skip"]
    assert (skip["reason"], skip["qty"], skip["client_order_id"]) == ("cap_per_symbol", 0, None)
    assert {item["client_order_id"]: (item["type"], item["time_in_force"], item["limit_price"])
            for item in packet["orders"]} == {
        "bk-20251127-close-XLF-b": ("market", "cls", None),
        "bk-20251127-close-AAPL-b": ("market", "cls", None)}
    assert packet["exposure_before"]["long"] > 0 and packet["exposure_before"]["short"] > 0
    assert packet["exposure_after"]["long"] > packet["exposure_before"]["long"]
    # The decision ids are the journal's.
    assert set(by_id) == {row["decision_id"] for row in env.store.decisions(B)}


def test_news_covers_entries_and_cap_skips_inside_the_window_only(env):
    run(env, A)
    run(env, B)
    packet = load(env, B, "decision")
    generated = datetime.fromisoformat(packet["generated_at"])
    # XLF is an entry, SPY a cap skip; AAPL has no news, JPM no decision.
    assert set(packet["news"]) == {"XLF", "SPY"}
    assert len(packet["news"]["XLF"]) == env.config.llm.news_items_per_symbol == 5
    for items in packet["news"].values():
        for item in items:
            check(item, NEWS_ITEM, "news item")
            created = datetime.fromisoformat(item["created_at"])
            assert generated - timedelta(hours=72) <= created <= generated
    headlines = [item["headline"] for item in packet["news"]["XLF"]]
    assert "from the future" not in headlines and "too old" not in headlines


def test_a_news_failure_gives_an_empty_object_and_never_fails_the_run(env, monkeypatch):
    def broken(*args, **kwargs):
        raise TimeoutError("news service down")

    monkeypatch.setattr(env.data, "news", broken, raising=False)
    result = runner.run_close(env.go(B, 15, 44), **env.deps())
    assert result["status"] == "completed" and result["orders"] == 4
    packet = load(env, B, "decision")
    check(packet, DECISION_SCHEMA)
    assert packet["news"] == {}
    assert env.notifier.titles("warning") == []


def test_close_packet_matches_the_contract(env):
    for day in (A, B, C):
        run(env, day)
        check(load(env, day, "close"), CLOSE_SCHEMA)
    second, third = load(env, B, "close"), load(env, C, "close")
    assert (second["kind"], second["run_id"]) == ("close", "reconcile-2025-11-27")
    assert second["generated_at"] == "2025-11-27T21:20:00+00:00"
    assert sorted((lot["symbol"], lot["qty"]) for lot in second["opened_lots"]) == [
        ("AAPL", 5), ("XLF", 204)]
    assert {lot["symbol"] for lot in second["open_lots"]} == {"SPY", "QQQ", "XLF", "AAPL"}
    short = next(lot for lot in second["open_lots"] if lot["symbol"] == "QQQ")
    assert short["side"] == "short" and short["unrealised_bps"] == pytest.approx(
        -(short["last_price"] / short["entry_price"] - 1) * 1e4)
    order = second["orders"][0]
    assert (order["status"], order["filled_qty"], order["reject_reason"]) == ("filled",
                                                                              order["qty"], "")
    assert order["official_close"] == order["filled_avg_price"]
    assert order["slippage_bps_vs_close"] == pytest.approx(0.0)
    assert second["exposure"]["long"] > 0.19 and second["exposure"]["short"] > 0.02
    assert second["reconciliation"] == {"ok": True, "mismatches": []}

    assert third["opened_lots"] == [] and third["open_lots"] == []
    trades = {lot["symbol"]: lot for lot in third["closed_lots"]}
    assert set(trades) == {"SPY", "QQQ", "XLF", "AAPL"}
    xlf, qqq = trades["XLF"], trades["QQQ"]
    assert (xlf["holding_days"], qqq["holding_days"], xlf["exit_reason"]) == (
        1, 2, "close_above_exit_sma")
    assert xlf["pnl_bps"] == pytest.approx(300.0) and xlf["pnl"] == pytest.approx(
        204 * (xlf["exit_price"] - xlf["entry_price"]))
    assert xlf["benchmark_bps"] == pytest.approx(300.0)
    assert xlf["excess_bps"] == pytest.approx(0.0, abs=1e-6)
    # A short that fell 1.5% and then 3% more made money; the benchmark leg is side-signed.
    assert qqq["pnl_bps"] > 0 and qqq["pnl"] > 0
    assert qqq["excess_bps"] == pytest.approx(qqq["pnl_bps"] + qqq["benchmark_bps"])
    assert third["schedule"] == {"sessions_expected": 3, "close_runs_completed": 3,
                                 "missed_sessions": []}
    assert [row["session_date"] for row in third["equity_tail"]] == [
        day.isoformat() for day in (A, B, C)]
    assert third["equity_tail"][-1]["equity"] == third["account"]["equity"]


def test_events_are_those_since_the_previous_close_packet(env):
    run(env, A)
    env.store.log_event("warning", "note", "between A and B")
    run(env, B)
    first, second = load(env, A, "close"), load(env, B, "close")
    assert "between A and B" not in [event["message"] for event in first["events"]]
    assert [event["message"] for event in second["events"]] == ["between A and B"]
    # Writing the same session's packet again starts from the same event.
    env.store.log_event("info", "note", "late on B")
    path = outbox.write_close_packet(
        env.store, session_date=B, generated_at=at(B, 16, 40), run_id="reconcile-2025-11-27",
        risk_mode=runner.risk.current_mode(env.store, B), account=env.broker.account(),
        exposure=runner.exposure(env.store.open_lots(), {}, 100_000.0), prices={},
        mismatches=[], sessions=[A, B])
    again = json.loads(path.read_text(encoding="utf-8"))
    assert [event["message"] for event in again["events"]] == ["between A and B", "late on B"]
    check(again, CLOSE_SCHEMA)


def test_a_missed_session_and_a_break_show_in_the_close_packet(env):
    run(env, A)
    run(env, B, do_close=False)                          # the trader was down at decision time
    env.go(C, 10, 0)
    env.world.inject_position("JPM", 3)
    run(env, C)
    packet = load(env, C, "close")
    check(packet, CLOSE_SCHEMA)
    assert packet["schedule"] == {"sessions_expected": 3, "close_runs_completed": 2,
                                  "missed_sessions": [B.isoformat()]}
    assert packet["reconciliation"] == {"ok": False, "mismatches": [
        {"symbol": "JPM", "journal_qty": 0, "broker_qty": 3}]}
    assert any(event["kind"] == "unreconciled_position" and event["level"] == "critical"
               for event in packet["events"])


def test_packets_are_plain_json_with_nulls_for_missing_values(env):
    run(env, A)
    text = outbox.packet_path(env.store, A, "decision").read_text(encoding="utf-8")
    assert "NaN" not in text and "Infinity" not in text
    leftovers = [path.name for path in (env.store.runtime_dir / "outbox" / A.isoformat()).iterdir()]
    assert sorted(leftovers) == ["close.json", "decision.json"]     # no temp files left behind


def test_a_catch_up_packet_never_shows_a_later_sessions_account(env):
    runner.run_close(env.go(A, 15, 44), **env.deps())
    env.world.set_drift_bps(-300.0)
    runner.run_reconcile(env.go(B, 11, 0), session_date=A, **env.deps())
    packet = load(env, A, "close")
    check(packet, {**CLOSE_SCHEMA, "account": {key: type(None) for key in ACCOUNT},
                   "exposure": {key: type(None) for key in SIDES}})
    assert packet["opened_lots"] and packet["orders"]
