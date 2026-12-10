"""Command-line tests.  Every command runs against the simulator through a
substituted ``build_context``; nothing here can reach a broker."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from book import cli, execution, risk, runner
from book.alerts import NullNotifier
from book.alpaca import BrokerUnavailable, CredentialsError
from book.config import load_config, runtime_dir
from book.models import RiskMode, Side
from book.sim import SimBroker
from book.store import Store
from tests.test_execution import SLEEVES, Env, held_lot, random_bars, scenario_bars, scenario_days

FAKE_KEYS = {"ALPACA_API_KEY": "not-a-real-key", "ALPACA_SECRET_KEY": "not-a-real-secret"}


class QuickBroker(SimBroker):
    """Fills marketable limit day orders at once, as the paper account does."""

    def submit(self, request):
        order = super().submit(request)
        if request.type == "limit" and request.time_in_force == "day" and order.is_open:
            self.world._take(order, request.limit_price)
        return self.world.orders[request.client_order_id]


@dataclass
class Harness:
    env: Env
    config_path: Path
    offline_calls: list[bool] = field(default_factory=list)
    naps: list[float] = field(default_factory=list)
    last: cli.Context | None = None
    fail_online: Exception | None = None

    def build(self, config, env_map, *, offline: bool = False, config_path=None) -> cli.Context:
        self.offline_calls.append(offline)
        if not offline and self.fail_online is not None:
            raise self.fail_online
        sim = self.env
        store = Store(sim.store.runtime_dir, clock=lambda: sim.world.now)
        self.last = cli.Context(config, store, sim.notifier, None if offline else sim.broker,
                                None if offline else sim.data, now=lambda: sim.world.now,
                                sleep=self.nap)
        return self.last

    def nap(self, seconds: float) -> None:
        self.naps.append(seconds)
        self.last.stop.set()                         # ends `serve` after one step

    def run(self, *argv: str, env_map: dict | None = None) -> int:
        env_map = {**FAKE_KEYS, "BOOK_RUNTIME_DIR": str(self.env.store.runtime_dir),
                   **(env_map or {})}
        return cli.main(["--config", str(self.config_path), *argv], env=env_map, build=self.build)

    def day_cycle(self, day: date) -> None:
        runner.run_close(self.env.go(day, 15, 44), **self.env.deps())
        runner.run_reconcile(self.env.go(day, 16, 20), **self.env.deps())


def write_config(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "universe": {"index_etfs": ["SPY", "QQQ"], "sector_etfs": {"XLF": "Financials"},
                     "stocks_file": None,
                     "stocks": {"AAPL": "Information Technology", "JPM": "Financials"},
                     "filters": {"min_history_bars": 210}},
        "sleeves": SLEEVES, "data": {"history_bars": 260},
        "paths": {"runtime_dir": str(tmp_path / "runtime")}}), encoding="utf-8")
    return path


@pytest.fixture
def cfg(tmp_path) -> Path:
    return write_config(tmp_path)


@pytest.fixture
def h(tmp_path, cfg) -> Harness:
    env = Env.build(tmp_path, scenario_bars(), config=load_config(cfg))
    env.broker = QuickBroker(env.world)
    yield Harness(env, cfg)
    env.store.close()


@pytest.fixture
def days(h) -> list[date]:
    return scenario_days(h.env.world.bars)


def mode_of(h: Harness) -> RiskMode:
    return risk.current_mode(h.env.store, h.env.world.now.date())


# --------------------------------------------------------------------------
# Parsing and exit codes
# --------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [
    ["doctor"],
    ["paper-smoke", "--confirm", "PAPER"],
    ["paper-smoke", "--confirm", "PAPER", "--symbol", "QQQ", "--cls", "--timeout", "5"],
    ["serve"], ["run-close"], ["run-reconcile"], ["run-reconcile", "--session-date", "2026-03-02"],
    ["run-monitor"], ["status"], ["status", "--offline"],
    ["pause", "--reason", "holiday"], ["resume"], ["resume", "--ack-drawdown"],
    ["kill", "--reason", "something is wrong"], ["unkill"],
    ["flatten", "--confirm", "PAPER"], ["adopt", "--symbol", "XLF"],
    ["adopt", "--symbol", "XLF", "--confirm", "PAPER"], ["alert-test"],
    ["backtest", "--start", "2024-01-02", "--end", "2025-12-31"],
    ["backtest", "--start", "2024-01-02", "--end", "2025-12-31", "--cost-multiplier", "2",
     "--cache-dir", "/somewhere"],
    ["replay", "--start", "2024-01-02", "--end", "2025-12-31", "--store-dir", "/somewhere"],
    ["report", "fidelity"], ["report", "performance"], ["report", "evaluate"],
    ["report", "costs", "--out", "costs.md"],
    ["--debug", "--config", "other.yaml", "status"],
])
def test_every_command_parses(argv):
    args = cli.build_parser().parse_args(argv)
    assert args.command in {"doctor", "backtest", "replay", *cli._COMMANDS}


@pytest.mark.parametrize("argv", [
    [], ["nonsense"], ["pause"], ["kill"], ["adopt"], ["report", "nonsense"], ["report"],
    ["backtest", "--start", "yesterday", "--end", "2025-01-01"],
    ["backtest", "--start", "2025-01-01"],
    ["run-reconcile", "--session-date", "03/02/2026"],
])
def test_usage_errors_exit_with_code_two(argv, capsys):
    assert cli.main(argv, env={}) == 2
    assert "usage:" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [
    ["paper-smoke"], ["paper-smoke", "--confirm", "paper"], ["paper-smoke", "--cls"],
    ["flatten"], ["flatten", "--confirm", "YES"],
])
def test_order_placing_commands_refuse_without_the_confirmation_word(h, days, argv, capsys):
    h.env.go(days[0], 11, 0)
    assert h.run(*argv) == 2
    assert "--confirm PAPER" in capsys.readouterr().err
    assert h.offline_calls == [] and h.env.world.orders == {}


def test_a_missing_config_is_a_configuration_error(tmp_path, capsys):
    assert cli.main(["--config", str(tmp_path / "absent.yaml"), "status"], env={}) == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("error: config file not found")
    assert "Traceback" not in captured.err


def test_unexpected_errors_print_one_line_unless_debug(h, days, capsys):
    h.fail_online = RuntimeError("boom")
    assert h.run("run-close") == 1
    assert capsys.readouterr().err == "error: RuntimeError: boom (use --debug for details)\n"
    with pytest.raises(RuntimeError):
        cli.main(["--debug", "--config", str(h.config_path), "run-close"], env=FAKE_KEYS,
                 build=h.build)
    h.fail_online = BrokerUnavailable("the broker did not answer")
    assert h.run("run-monitor") == 1
    assert capsys.readouterr().err == "error: the broker did not answer\n"


def test_build_context_needs_credentials_before_it_creates_anything(tmp_path, cfg):
    config = load_config(cfg)
    target = tmp_path / "fresh"
    with pytest.raises(CredentialsError):
        cli.build_context(config, {"BOOK_RUNTIME_DIR": str(target)})
    assert not target.exists()
    assert cli.main(["--config", str(cfg), "run-close"],
                    env={"BOOK_RUNTIME_DIR": str(target)}) == 2
    assert not target.exists()
    ctx = cli.build_context(config, {"BOOK_RUNTIME_DIR": str(target)}, offline=True)
    assert (ctx.broker, ctx.data) == (None, None) and isinstance(ctx.notifier, NullNotifier)
    assert ctx.store.runtime_dir == target and target.is_dir()
    ctx.store.close()
    assert runtime_dir(config, {}, cfg) == tmp_path / "runtime"


# --------------------------------------------------------------------------
# doctor
# --------------------------------------------------------------------------

def test_doctor_passes_on_a_healthy_setup_and_sends_nothing(h, days, capsys):
    h.env.go(days[0], 11, 0)
    assert h.run("doctor") == 0
    out = capsys.readouterr().out
    assert out.count("[ ok ]") == 10 and "[FAIL]" not in out
    for name in ("configuration", "credentials", "paper endpoint", "account", "clock and calendar",
                 "quote", "daily bar", "asset flags", "runtime directory", "alert channels"):
        assert f"[ ok ] {name}: " in out
    assert "5 symbols, 0 not tradable, 0 not shortable" in out and "market open" in out
    assert "not-a-real" not in out and "All checks passed. No order was sent." in out
    assert h.env.world.orders == {}


def test_doctor_reports_every_failure_and_exits_non_zero(h, days, capsys):
    h.env.go(days[0], 11, 0)
    h.env.notifier = NullNotifier()
    h.env.world.flags = {"QQQ": replace(h.env.broker.asset_flags(["QQQ"])["QQQ"], shortable=False)}
    account = h.env.broker.account
    h.env.broker.account = lambda: replace(account(), shorting_enabled=False)
    assert h.run("doctor", env_map={"ALPACA_API_KEY": "", "ALPACA_SECRET_KEY": ""}) == 1
    out = capsys.readouterr().out
    assert "[FAIL] credentials: CredentialsError" in out
    assert "[FAIL] account: Failure: short sleeves are enabled but the account cannot" in out
    assert "[FAIL] alert channels: Failure: no alert channel is configured" in out
    assert "1 not shortable" in out and "3 check(s) failed" in out


def test_doctor_with_a_broken_config_or_no_broker(tmp_path, h, capsys):
    assert cli.main(["--config", str(tmp_path / "absent.yaml"), "doctor"], env=FAKE_KEYS,
                    build=h.build) == 1
    out = capsys.readouterr().out
    assert "[FAIL] configuration: ConfigError" in out and out.count("[skip]") == 8
    h.fail_online = BrokerUnavailable("no route to the broker")
    assert h.run("doctor") == 1
    out = capsys.readouterr().out
    assert "[FAIL] paper endpoint: BrokerUnavailable: no route" in out and out.count("[skip]") == 7


# --------------------------------------------------------------------------
# status and the risk commands
# --------------------------------------------------------------------------

def test_status_shows_the_book(h, days, capsys):
    a, b = days[0], days[1]
    h.day_cycle(a)
    h.env.go(b, 10, 0)
    assert h.run("status") == 0
    out = capsys.readouterr().out
    assert "Risk mode: running" in out and "Heartbeat: " in out
    assert f"Last closing equity: {h.env.store.equity_closes()[-1]['equity']:,.2f} on {a}" in out
    assert "Open lots: 2, unrealised" in out and "index_weak_close" in out and "short" in out
    assert f"Runs today ({b}): none" in out and "Open orders: 0" in out
    assert "Reconciliation: journal and broker positions agree" in out

    h.env.world.inject_position("JPM", 3)
    h.env.world.inject_foreign_order("AAPL", "buy", 1)
    runner.run_monitor(h.env.go(b, 10, 5), **h.env.deps())
    assert h.run("status") == 0
    out = capsys.readouterr().out
    assert "Reconciliation: JPM journal 0 broker 3" in out and "Foreign open orders: AAPL" in out
    assert f"Runs today ({b}): monitor completed" in out


def test_status_works_without_the_broker(h, days, capsys):
    h.day_cycle(days[0])
    assert h.run("status", "--offline") == 0
    out = capsys.readouterr().out
    assert h.offline_calls == [True] and "Broker not consulted" in out
    assert "Open lots: 2\n" in out and "Reconciliation" not in out
    h.fail_online = CredentialsError("set ALPACA_API_KEY and ALPACA_SECRET_KEY")
    assert h.run("status") == 0
    assert h.offline_calls[-2:] == [False, True]
    assert "Broker not available (set ALPACA_API_KEY" in capsys.readouterr().out


def test_pause_resume_kill_and_unkill(h, days, capsys):
    h.env.go(days[0], 11, 0)
    assert h.run("pause", "--reason", "holiday") == 0
    assert mode_of(h) is RiskMode.PAUSED and risk.stored_reason(h.env.store) == "holiday"
    assert "Risk mode running -> paused: holiday" in capsys.readouterr().out
    assert h.run("status", "--offline") == 0
    assert "Risk mode: paused (holiday)" in capsys.readouterr().out
    assert h.run("resume") == 0 and mode_of(h) is RiskMode.RUNNING
    assert h.run("resume") == 0
    assert "Already running" in capsys.readouterr().out

    assert h.run("kill", "--reason", "bad fills") == 0
    assert mode_of(h) is RiskMode.KILLED
    assert "No order of any kind will be sent" in capsys.readouterr().out
    for refused in (["resume"], ["pause", "--reason", "x"], ["flatten", "--confirm", "PAPER"]):
        assert h.run(*refused) == 1
        assert "killed" in capsys.readouterr().err
    assert mode_of(h) is RiskMode.KILLED
    assert h.run("unkill") == 0 and mode_of(h) is RiskMode.PAUSED
    assert h.run("unkill") == 1
    assert "error: the runner is not killed" in capsys.readouterr().err
    # None of these needed the broker except flatten, and each one was alerted.
    assert h.offline_calls.count(False) == 1
    assert h.env.notifier.titles("critical") == ["Risk mode killed"]


def test_resume_from_a_drawdown_needs_the_acknowledgement(h, days, capsys):
    h.env.go(days[0], 11, 0)
    risk._switch(h.env.store, risk._load(h.env.store), RiskMode.DRAWDOWN_PAUSE, "down 11%",
                 "critical")
    assert h.run("resume") == 1
    assert "--ack-drawdown" in capsys.readouterr().err and mode_of(h) is RiskMode.DRAWDOWN_PAUSE
    assert h.run("resume", "--ack-drawdown") == 0
    assert mode_of(h) is RiskMode.RUNNING and h.offline_calls == [True, False]
    reset = h.env.store.get_state(risk.STATE_KEY)["peak_reset"]
    assert reset == {"since": days[0].isoformat(), "equity": h.env.broker.account().equity}


def test_alert_test(h, days, capsys):
    h.env.go(days[0], 11, 0)
    assert h.run("alert-test") == 0
    assert h.env.notifier.titles("warning") == ["Alert test"] and h.offline_calls == [True]
    h.env.notifier = NullNotifier()
    assert h.run("alert-test") == 1
    assert "no alert channel is configured" in capsys.readouterr().err


# --------------------------------------------------------------------------
# flatten and adopt
# --------------------------------------------------------------------------

def test_flatten_closes_every_lot_with_market_orders_and_pauses(h, days, capsys):
    a, b = days[0], days[1]
    h.day_cycle(a)
    assert {lot.symbol for lot in h.env.store.open_lots()} == {"SPY", "QQQ"}
    h.env.go(b, 10, 0)
    assert h.run("flatten", "--confirm", "PAPER") == 0
    out = capsys.readouterr().out
    assert "2 flatten order(s) sent, 2 lot(s) closed, 0 lot(s) still open" in out
    rows = {row["client_order_id"]: row for row in h.env.store.orders(b)}
    assert set(rows) == {f"bk-{b:%Y%m%d}-flat-QQQ-b", f"bk-{b:%Y%m%d}-flat-SPY-s"}
    assert all((row["type"], row["time_in_force"], row["status"]) == ("market", "day", "filled")
               for row in rows.values())
    assert h.env.world.positions == {} and mode_of(h) is RiskMode.PAUSED
    assert {lot.exit_reason for lot in h.env.store.closed_lots()} == {cli.FLATTEN_REASON}
    assert execution.reconcile_positions(h.env.store, h.env.broker) == []
    # Paused: the close run of the day sends no entry.
    summary = runner.run_close(h.env.go(b, 15, 44), **h.env.deps())
    assert summary["status"] == "completed" and len(h.env.store.orders(b)) == 2
    # A second flatten has nothing to do and changes nothing.
    assert h.run("flatten", "--confirm", "PAPER") == 0
    assert "0 flatten order(s) sent" in capsys.readouterr().out


def test_flatten_refuses_outside_the_session_and_skips_busy_symbols(h, days, capsys):
    a, b, c = days[0], days[1], days[2]
    h.day_cycle(a)
    h.env.go(b, 8, 0)
    assert h.run("flatten", "--confirm", "PAPER") == 1
    assert "the market session is not open" in capsys.readouterr().err
    assert mode_of(h) is RiskMode.RUNNING and h.env.store.orders(b) == []
    h.day_cycle(b)
    runner.run_close(h.env.go(c, 15, 44), **h.env.deps())        # exits now work at the close
    before = dict(h.env.world.orders)
    h.env.go(c, 15, 46)
    assert h.run("flatten", "--confirm", "PAPER") == 0
    out = capsys.readouterr().out
    assert "0 flatten order(s) sent" in out and "Skipped AAPL, QQQ, SPY, XLF" in out
    assert h.env.world.orders == before and mode_of(h) is RiskMode.PAUSED


def test_adopt_shows_the_difference_and_only_changes_the_journal(h, days, capsys):
    h.env.go(days[0], 11, 0)
    held_lot(h.env, "XLF", 10, price=50.0)
    assert h.run("adopt", "--symbol", "xlf") == 0
    assert "The two agree; nothing to adopt." in capsys.readouterr().out
    h.env.world.inject_position("XLF", 4)                    # someone sold six by hand
    assert h.run("adopt", "--symbol", "XLF") == 0
    out = capsys.readouterr().out
    assert "XLF: journal +10 in 1 lot(s), broker +4." in out and "Nothing was changed" in out
    assert len(h.env.store.open_lots()) == 1
    assert h.run("adopt", "--symbol", "XLF", "--confirm", "PAPER") == 0
    out = capsys.readouterr().out
    assert "Closed 1 journal lot(s) in XLF" in out and "No order was sent" in out
    assert "The broker still holds +4 XLF" in out
    lot = h.env.store.closed_lots()[0]
    assert (lot.exit_reason, lot.exit_date, lot.qty) == (cli.ADOPT_REASON, days[0], 10)
    assert lot.exit_price == pytest.approx(h.env.world.price("XLF"))
    assert h.env.world.orders == {} and h.env.world.positions == {"XLF": 4}
    assert [row["kind"] for row in h.env.store.events(min_level="warning")] == ["operator_adopt"]
    assert h.run("adopt", "--symbol", "XLF", "--confirm", "PAPER") == 0
    assert "holds no lot in this symbol" in capsys.readouterr().out


# --------------------------------------------------------------------------
# paper-smoke
# --------------------------------------------------------------------------

def test_paper_smoke_buys_and_sells_one_share(h, days, capsys):
    a = days[0]
    h.env.go(a, 11, 0)
    assert h.run("paper-smoke", "--confirm", "PAPER", "--symbol", "qqq") == 0
    out = capsys.readouterr().out
    assert "buy 1 QQQ at " in out and "sell 1 QQQ at " in out and "Smoke test passed" in out
    orders = h.env.world.orders
    assert set(orders) == {f"bk-{a:%Y%m%d}-smoke-QQQ-b", f"bk-{a:%Y%m%d}-smoke-QQQ-s"}
    assert all((item.type, item.time_in_force, item.qty, item.status) == (
        "limit", "day", 1, "filled") for item in orders.values())
    assert h.env.world.positions == {} and h.env.store.orders() == []
    assert h.env.store.get_state(execution.SMOKE_ORDERS_KEY) == []
    # A second run the same day uses fresh order ids.
    assert h.run("paper-smoke", "--confirm", "PAPER", "--symbol", "QQQ") == 0
    assert f"bk-{a:%Y%m%d}-smoke-QQQ-b-r1" in h.env.world.orders and h.env.world.positions == {}


def test_paper_smoke_refuses_outside_the_session_and_cancels_an_unfilled_order(h, days, capsys):
    a = days[0]
    h.env.go(a, 8, 0)
    assert h.run("paper-smoke", "--confirm", "PAPER") == 1
    assert "the market session is not open" in capsys.readouterr().err
    assert h.env.world.orders == {}
    h.env.broker = SimBroker(h.env.world)                  # limit orders rest until the close
    h.env.go(a, 11, 0)
    assert h.run("paper-smoke", "--confirm", "PAPER", "--timeout", "6") == 1
    assert "filled 0 of 1 within 6 s and was cancelled" in capsys.readouterr().err
    order = h.env.world.orders[f"bk-{a:%Y%m%d}-smoke-SPY-b"]
    assert order.status == "canceled" and h.naps == [2.0, 2.0, 2.0]
    h.env.world.reject_next("SPY", "account is restricted")
    assert h.run("paper-smoke", "--confirm", "PAPER") == 1
    assert "the buy order was rejected: account is restricted" in capsys.readouterr().err
    assert h.env.world.positions == {}


def test_cls_smoke_records_the_answer_and_the_share_is_sold_later(h, days, capsys):
    a, b = days[0], days[1]
    h.env.go(a, 11, 0)
    h.env.world.reject_next("JPM", "cls orders are not enabled")
    assert h.run("paper-smoke", "--confirm", "PAPER", "--symbol", "JPM", "--cls") == 0
    out = capsys.readouterr().out
    assert "REFUSED the market-on-close order: cls orders are not enabled" in out
    answer = h.env.store.get_state(cli.SMOKE_CLS_KEY)
    assert (answer["accepted"], answer["reason"]) == (False, "cls orders are not enabled")
    assert h.env.store.get_state(execution.SMOKE_ORDERS_KEY) == []

    assert h.run("paper-smoke", "--confirm", "PAPER", "--symbol", "JPM", "--cls") == 0
    out = capsys.readouterr().out
    assert "ACCEPTED the market-on-close order" in out and "sold by the next smoke run" in out
    answer = h.env.store.get_state(cli.SMOKE_CLS_KEY)
    assert (answer["accepted"], answer["session"], answer["symbol"]) == (True, a.isoformat(), "JPM")
    order = h.env.world.orders[answer["order_id"]]
    assert (order.type, order.time_in_force, order.qty, order.is_open) == ("market", "cls", 1, True)
    # A working smoke order blocks another smoke run; the book keeps trading around it.
    assert h.run("paper-smoke", "--confirm", "PAPER", "--symbol", "JPM") == 1
    assert "is still working" in capsys.readouterr().err
    h.day_cycle(a)
    assert h.env.world.positions["JPM"] == 1
    assert execution.reconcile_positions(h.env.store, h.env.broker) == []
    assert h.env.notifier.titles("critical") == []

    h.env.go(b, 10, 0)
    assert h.run("flatten", "--confirm", "PAPER") == 0
    assert "Selling 1 JPM left by an earlier smoke run." in capsys.readouterr().out
    assert h.env.world.positions == {} and h.env.store.get_state(execution.SMOKE_ORDERS_KEY) == []


def test_the_next_smoke_run_sells_the_share_left_by_a_cls_test(h, days, capsys):
    a, b = days[0], days[1]
    h.env.go(a, 11, 0)
    assert h.run("paper-smoke", "--confirm", "PAPER", "--symbol", "JPM", "--cls") == 0
    h.env.go(b, 10, 0)
    assert h.env.world.positions == {"JPM": 1}
    assert h.run("paper-smoke", "--confirm", "PAPER", "--symbol", "JPM") == 0
    out = capsys.readouterr().out
    assert out.index("Selling 1 JPM left") < out.index("buy 1 JPM") < out.index("Smoke test passed")
    assert h.env.world.positions == {} and h.env.store.get_state(execution.SMOKE_ORDERS_KEY) == []
    h.env.go(b, 15, 55)                                   # past the cutoff for cls orders
    before = dict(h.env.world.orders)
    assert h.run("paper-smoke", "--confirm", "PAPER", "--symbol", "JPM", "--cls") == 1
    assert "market-on-close orders are only accepted" in capsys.readouterr().err
    assert h.env.world.orders == before


# --------------------------------------------------------------------------
# Cycles, the service and the reports
# --------------------------------------------------------------------------

def test_single_cycles_from_the_command_line(h, days, capsys):
    a, b = days[0], days[1]
    h.env.go(a, 11, 0)
    assert h.run("run-monitor") == 0
    assert json.loads(capsys.readouterr().out)["status"] == "completed"
    h.env.go(a, 15, 44)
    assert h.run("run-close") == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "completed" and len(h.env.store.orders(a)) == 2
    assert h.run("run-reconcile") == 0
    assert json.loads(capsys.readouterr().out)["status"] == "not_due"
    h.env.go(b, 15, 58)
    assert h.run("run-close") == 1
    assert json.loads(capsys.readouterr().out)["status"] == "too_late"
    assert h.run("run-reconcile", "--session-date", a.isoformat()) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "completed"
    assert len(h.env.store.open_lots()) == 2


def test_serve_runs_the_loop_until_stopped(h, days, capsys):
    h.env.go(days[0], 11, 0)
    assert h.run("serve") == 0
    out = capsys.readouterr().out
    assert "Service loop started" in out and "Service loop stopped" in out
    kinds = [row["kind"] for row in h.env.store.events()]
    assert kinds[0] == "serve_started" and kinds[-1] == "serve_stopped" and len(h.naps) == 1
    assert h.env.store.get_run("monitor", days[0])["status"] == "completed"


def test_reports_from_the_command_line(h, days, tmp_path, capsys):
    for day in days:
        h.day_cycle(day)
    h.env.go(days[3], 20, 0)
    assert h.run("report", "fidelity") == 0
    out = capsys.readouterr().out
    assert "Overall: NOT YET DUE (4 of 20 sessions so far)." in out
    assert h.offline_calls == [False]
    assert h.run("report", "performance") == 0
    assert "Sample-size warning" in capsys.readouterr().out
    assert h.run("report", "evaluate") == 0
    assert "Refusing to compute before" in capsys.readouterr().out
    target = tmp_path / "costs.md"
    assert h.run("report", "costs", "--out", str(target)) == 0
    assert capsys.readouterr().out == f"Report written to {target}\n"
    assert "index_etf" in target.read_text(encoding="utf-8")
    assert h.offline_calls == [False, True, True, True]


def test_fidelity_does_not_count_a_session_still_in_progress(h, days, capsys):
    h.day_cycle(days[0])
    h.env.go(days[1], 11, 0)
    assert h.run("report", "fidelity") == 0
    assert "Sessions expected: 1." in capsys.readouterr().out
    h.env.go(days[2], 11, 0)                              # the whole of the second session missed
    assert h.run("report", "fidelity") == 0
    out = capsys.readouterr().out
    assert "Overall: NOT PASSED." in out and "Sessions expected: 2. Close runs completed: 1." in out


# --------------------------------------------------------------------------
# backtest and replay
# --------------------------------------------------------------------------

@pytest.fixture
def public(monkeypatch) -> dict[str, Any]:
    """Stands in for the public data download."""
    seen: dict[str, Any] = {}
    bars = random_bars(["SPY", "QQQ", "XLF", "AAPL", "JPM"], sessions=330)

    def fake(symbols, cache_dir):
        seen.update(symbols=list(symbols), cache_dir=Path(cache_dir))
        return bars

    monkeypatch.setattr(cli, "load_daily", fake)
    seen["bars"] = bars
    return seen


def test_backtest_prints_the_summary(cfg, tmp_path, public, capsys):
    index = public["bars"]["SPY"].index
    start, end = index[270].date().isoformat(), index[-1].date().isoformat()
    env_map = {"BOOK_RUNTIME_DIR": str(tmp_path / "rt")}
    assert cli.main(["--config", str(cfg), "backtest", "--start", start, "--end", end,
                     "--cost-multiplier", "2"], env=env_map) == 0
    summary = json.loads(capsys.readouterr().out)
    assert (summary["sessions"], summary["start"], summary["cost_multiplier"]) == (60, start, 2.0)
    assert summary["trades"] > 0 and set(summary["sleeves"]) <= {item["name"] for item in SLEEVES}
    assert public["symbols"] == ["AAPL", "JPM", "QQQ", "SPY", "XLF"]
    assert public["cache_dir"] == tmp_path / "rt" / "cache" and not (tmp_path / "rt").exists()
    assert cli.main(["--config", str(cfg), "backtest", "--start", end, "--end", start],
                    env=env_map) == 2
    assert "--end is before --start" in capsys.readouterr().err


def test_replay_leaves_a_journal_that_the_reports_can_read(cfg, tmp_path, public, capsys):
    index = public["bars"]["SPY"].index
    start, end = index[270].date().isoformat(), index[-1].date().isoformat()
    env_map = {"BOOK_RUNTIME_DIR": str(tmp_path / "rt")}
    argv = ["--config", str(cfg), "replay", "--start", start, "--end", end, "--cache-dir",
            str(tmp_path / "cache")]
    assert cli.main(argv, env=env_map) == 0
    result = json.loads(capsys.readouterr().out)
    folder = tmp_path / "rt" / "replay" / f"{start}_{end}"
    assert result["journal"] == str(folder) and (folder / "journal.sqlite3").exists()
    assert result["statuses"] == {"run_close:completed": 60, "run_reconcile:completed": 60}
    assert public["cache_dir"] == tmp_path / "cache"
    assert cli.main(argv, env=env_map) == 2
    assert "already holds a journal" in capsys.readouterr().err
    assert cli.main(["--config", str(cfg), "report", "performance"],
                    env={"BOOK_RUNTIME_DIR": str(folder)}) == 0
    assert f"| total | {result['closed_trades']} |" in capsys.readouterr().out


def test_backtest_can_use_the_costs_measured_from_the_journal(cfg, tmp_path, public, capsys):
    index = public["bars"]["SPY"].index
    start, end = index[270].date().isoformat(), index[-1].date().isoformat()
    env_map = {"BOOK_RUNTIME_DIR": str(tmp_path / "rt")}
    argv = ["--config", str(cfg), "backtest", "--start", start, "--end", end, "--measured-costs"]
    assert cli.main(argv, env=env_map) == 1
    assert "--measured-costs needs a journal" in capsys.readouterr().err
    Store(tmp_path / "rt").close()                      # an empty journal: the assumptions stand
    assert cli.main(argv, env=env_map) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["measured_costs"] == {"index_etf": 2.0, "sector_etf": 2.0, "stock": 3.0}


def test_research_commands_fail_cleanly_without_benchmark_data(cfg, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_daily", lambda symbols, cache_dir: {})
    assert cli.main(["--config", str(cfg), "backtest", "--start", "2025-01-02", "--end",
                     "2025-06-30"], env={"BOOK_RUNTIME_DIR": str(tmp_path / "rt")}) == 1
    assert "error: no public data for the benchmark SPY" in capsys.readouterr().err
    assert not (tmp_path / "rt").exists()


def test_module_entry_point_exists():
    import book.__main__ as entry
    assert entry.main is cli.main and Side.LONG.sign == 1


# --------------------------------------------------------------------------
# Regressions from the review
# --------------------------------------------------------------------------

def test_flatten_leaves_a_symbol_that_does_not_reconcile_alone(h, days, capsys):
    a, b = days[0], days[1]
    h.day_cycle(a)
    h.env.world.inject_position("SPY", 0)                # closed outside the book
    h.env.go(b, 10, 0)
    assert h.run("flatten", "--confirm", "PAPER") == 1
    out = capsys.readouterr().out
    assert "Skipped SPY: the journal holds +80 and the broker +0" in out and "adopt" in out
    assert list(h.env.world.orders.keys() - {f"bk-{a:%Y%m%d}-close-SPY-b",
                                             f"bk-{a:%Y%m%d}-close-QQQ-s"}) == [
        f"bk-{b:%Y%m%d}-flat-QQQ-b"]
    assert "SPY" not in h.env.world.positions
    assert [lot.symbol for lot in h.env.store.open_lots()] == ["SPY"]


def test_doctor_fails_when_history_came_from_the_fallback_feed(h, days, capsys):
    h.env.go(days[0], 11, 0)
    h.env.data.last_history_feed = "iex"
    assert h.run("doctor") == 1
    out = capsys.readouterr().out
    assert "[FAIL] daily bar: Failure: daily history came from the iex feed, not sip" in out


def test_report_fidelity_works_on_the_journal_without_credentials(h, days, capsys):
    for day in days:
        h.day_cycle(day)
    h.fail_online = CredentialsError("set ALPACA_API_KEY and ALPACA_SECRET_KEY")
    assert h.run("report", "fidelity") == 0
    captured = capsys.readouterr()
    assert "Sessions expected: 4. Close runs completed: 4." in captured.out
    assert "The broker calendar was not consulted" in captured.out
    assert "Broker not available" in captured.err and h.offline_calls == [False, True]


def test_a_failed_cycle_logs_no_traceback_unless_debug(h, days, caplog, monkeypatch):
    h.env.go(days[0], 15, 44)

    def broken(*args, **kwargs):
        raise KeyError("feed answered with an unexpected payload")

    monkeypatch.setattr(h.env.data, "daily_bars", broken)
    caplog.set_level("WARNING", logger="book.runner")
    assert h.run("run-close") == 1
    [record] = [item for item in caplog.records if item.name == "book.runner"]
    assert record.getMessage().startswith("close run failed: KeyError")
    assert record.exc_info is None
    caplog.clear()
    caplog.set_level("DEBUG", logger="book.runner")
    assert h.run("run-close") == 1
    assert [item.exc_info is not None for item in caplog.records if item.name == "book.runner"
            and item.levelname == "ERROR"] == [True]


def test_trading_commands_refuse_while_another_process_holds_the_journal(h, days, capsys):
    h.day_cycle(days[0])
    h.env.go(days[1], 10, 0)
    with runner.trader_lock(h.env.store.runtime_dir):
        assert h.run("flatten", "--confirm", "PAPER") == 1
        assert h.run("run-close") == 1
    err = capsys.readouterr().err
    assert err.count("error: another process is working on this journal") == 2
    assert mode_of(h) is RiskMode.RUNNING and len(h.env.world.orders) == 2
