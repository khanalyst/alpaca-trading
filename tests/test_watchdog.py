"""Watchdog tests: heartbeat classification, alert policy and the CLI."""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from book.models import UTC
from book.store import Store, atomic_write_json
from book.watchdog import Watchdog, check_heartbeat, main, run

REPO = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
STALE = 900


class Notes:
    """Notifier fake that records every alert."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str, str | None]] = []

    def send(self, level, title, body="", *, key=None) -> bool:
        self.sent.append((level, title, body, key))
        return True

    def levels(self) -> list[str]:
        return [item[0] for item in self.sent]


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "runtime") as item:
        yield item


def minutes(count: float) -> datetime:
    return T0 + timedelta(minutes=count)


def test_check_heartbeat_classifies_every_state(store, tmp_path):
    path = store.heartbeat_path
    assert check_heartbeat(path, T0, STALE) == (
        False, "The heartbeat file is missing or unreadable.")
    store.write_heartbeat("ok", "monitor cycle", T0)
    ok, reason = check_heartbeat(path, minutes(15), STALE)
    assert ok and reason == "Heartbeat is 900 s old, status ok."
    ok, reason = check_heartbeat(path, minutes(15) + timedelta(seconds=1), STALE)
    assert not ok and reason == "The last heartbeat is 901 s old (limit 900 s)."
    assert check_heartbeat(path, T0 - timedelta(seconds=5), STALE)[0]    # small clock skew

    for status in ("error", "paused", "killed", "drawdown_pause"):
        store.write_heartbeat(status, "why", T0)
        assert check_heartbeat(path, T0, STALE) == (
            False, f"The trader reports status {status}: why")
    store.write_heartbeat("daily_loss_stop", "", T0)          # entries blocked, trader healthy
    assert check_heartbeat(path, T0, STALE)[0]

    atomic_write_json(path, {"status": "ok"})
    assert check_heartbeat(path, T0, STALE) == (False, "The heartbeat file has no valid timestamp.")
    path.write_text("not json")
    assert not check_heartbeat(path, T0, STALE)[0]
    assert not check_heartbeat(tmp_path / "nowhere" / "heartbeat.json", T0, STALE)[0]


def test_stale_heartbeat_alerts_critically_then_recovers(store):
    notes = Notes()
    dog = Watchdog(store.heartbeat_path, STALE, notes, T0)
    store.write_heartbeat("ok", "", T0)
    assert dog.tick(minutes(1)) is True and notes.sent == []

    assert dog.tick(minutes(16)) is False
    assert dog.tick(minutes(17)) is False
    assert notes.levels() == ["critical", "critical"]
    level, title, body, key = notes.sent[0]
    assert title == "Trader heartbeat stale" and "960 s old" in body
    assert key == notes.sent[1][3] == "watchdog:stale:1"     # one incident: the notifier spaces it

    store.write_heartbeat("ok", "", minutes(18))
    assert dog.tick(minutes(18)) is True and dog.tick(minutes(19)) is True
    assert notes.levels() == ["critical", "critical", "info"]
    assert notes.sent[2][1] == "Trader recovered" and "Previous state: stale" in notes.sent[2][2]
    assert notes.sent[2][3] is None                           # recovery is never suppressed

    assert dog.tick(minutes(40)) is False                     # a second outage: a new incident
    assert notes.sent[3][3] == "watchdog:stale:2"


def test_paused_states_alert_once_per_change_at_warning_level(store):
    notes = Notes()
    dog = Watchdog(store.heartbeat_path, STALE, notes, T0)
    store.write_heartbeat("paused", "operator pause", T0)
    assert dog.tick(T0) is False and dog.tick(minutes(1)) is False and dog.tick(minutes(2)) is False
    assert notes.sent == [("warning", "Trader is paused",
                           "The trader reports status paused: operator pause", "watchdog:paused:1")]

    store.write_heartbeat("drawdown_pause", "", minutes(3))
    dog.tick(minutes(3))
    dog.tick(minutes(4))
    assert notes.sent[1][:2] == ("warning", "Trader is drawdown pause") and len(notes.sent) == 2
    store.write_heartbeat("killed", "", minutes(5))
    dog.tick(minutes(5))
    store.write_heartbeat("error", "close run failed", minutes(6))
    dog.tick(minutes(6))
    dog.tick(minutes(7))
    assert notes.levels() == ["warning", "warning", "warning", "critical", "critical"]
    assert notes.sent[3][1] == "Trader heartbeat error" and "close run failed" in notes.sent[3][2]
    store.write_heartbeat("ok", "", minutes(8))
    dog.tick(minutes(8))
    assert notes.levels()[-1] == "info"


def test_missing_heartbeat_gets_a_start_up_grace_period(tmp_path):
    notes = Notes()
    path = tmp_path / "runtime" / "heartbeat.json"
    dog = Watchdog(path, STALE, notes, T0)
    assert dog.tick(minutes(1)) is False and dog.tick(minutes(15)) is False
    assert notes.sent == []                                   # the trader may still be starting
    assert dog.tick(minutes(16)) is False
    assert notes.sent[0][:2] == ("critical", "Trader heartbeat missing")

    atomic_write_json(path, {"ts": minutes(17).isoformat(), "status": "ok", "detail": ""})
    assert dog.tick(minutes(17)) is True and notes.levels() == ["critical", "info"]
    path.unlink()
    assert dog.tick(minutes(18)) is False                     # no grace once it has been seen
    assert notes.levels() == ["critical", "info", "critical"]


def test_run_loops_and_survives_a_failing_check(store):
    class Flaky(Notes):
        def send(self, level, title, body="", *, key=None) -> bool:
            super().send(level, title, body, key=key)
            raise RuntimeError("notifier exploded")

    notes, naps = Flaky(), []
    clock = iter(minutes(index) for index in range(20, 30))
    store.write_heartbeat("ok", "", T0)                       # already stale at minute 20
    run(store.heartbeat_path, STALE, notes, interval=60.0, clock=lambda: next(clock),
        sleep=naps.append, cycles=3)
    assert naps == [60.0, 60.0, 60.0] and notes.levels() == ["critical"] * 3


def write_config(tmp_path: Path) -> Path:
    config = tmp_path / "config.yaml"
    config.write_text("universe:\n  stocks: {AAPL: Information Technology}\n"
                      "schedule: {heartbeat_stale_seconds: 600}\n"
                      "paths: {runtime_dir: ignored}\n")
    return config


def test_main_once_is_a_healthcheck(tmp_path, monkeypatch, capsys):
    config = write_config(tmp_path)
    runtime = tmp_path / "rt"
    monkeypatch.setenv("BOOK_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("BOOK_CONFIG", str(config))
    assert main(["--once"]) == 1
    assert "missing" in capsys.readouterr().out

    with Store(runtime) as store:
        store.write_heartbeat("ok", "", datetime.now(UTC))
        assert main(["--once", "--config", str(config)]) == 0
        assert "status ok" in capsys.readouterr().out
        store.write_heartbeat("ok", "", datetime.now(UTC) - timedelta(seconds=601))
        assert main(["--once"]) == 1                          # the configured limit is 600 s
        store.write_heartbeat("killed", "operator", datetime.now(UTC))
        assert main(["--once"]) == 1


def test_module_entry_point_exit_codes(tmp_path):
    config = write_config(tmp_path)
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO), "BOOK_CONFIG": str(config),
           "BOOK_RUNTIME_DIR": str(tmp_path / "rt"), "PYTHONDONTWRITEBYTECODE": "1"}
    command = [sys.executable, "-m", "book.watchdog", "--once"]
    missing = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, text=True)
    assert missing.returncode == 1 and "missing" in missing.stdout
    with Store(tmp_path / "rt") as store:
        store.write_heartbeat("ok", "", datetime.now(UTC))
    healthy = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, text=True)
    assert healthy.returncode == 0, healthy.stderr
