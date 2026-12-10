"""Watchdog: reads the trader's heartbeat and raises the alarm.

It holds no broker or LLM credentials.  ``python -m book.watchdog`` loops
forever; ``python -m book.watchdog --once`` prints the verdict and exits 0
(healthy) or 1, for use as a container healthcheck.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Sequence

from .alerts import build_notifier
from .config import load_config
from .interfaces import Notifier
from .models import UTC
from .store import read_heartbeat

log = logging.getLogger(__name__)

PAUSED_STATES = ("paused", "killed", "drawdown_pause")
INTERVAL_SECONDS = 60.0


def _state(path: Path | str, now: datetime, stale_seconds: float) -> tuple[str, str]:
    """Classify the heartbeat: "ok", "missing", "stale", "error" or one of
    the paused states, with a sentence for the operator."""
    beat = read_heartbeat(path)
    if beat is None:
        return "missing", "The heartbeat file is missing or unreadable."
    try:
        age = (now - datetime.fromisoformat(beat["ts"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return "missing", "The heartbeat file has no valid timestamp."
    if age > stale_seconds:
        return "stale", (f"The last heartbeat is {int(age)} s old "
                         f"(limit {int(stale_seconds)} s).")
    status = str(beat.get("status", ""))
    if status == "error" or status in PAUSED_STATES:
        detail = beat.get("detail")
        return status, f"The trader reports status {status}" + (f": {detail}" if detail else ".")
    return "ok", f"Heartbeat is {int(age)} s old, status {status or 'unknown'}."


def check_heartbeat(path: Path | str, now: datetime, stale_seconds: float) -> tuple[bool, str]:
    """(healthy, reason).  Unhealthy when the heartbeat is missing, older than
    ``stale_seconds``, or reports error, paused, killed or drawdown_pause."""
    state, reason = _state(path, now, stale_seconds)
    return state == "ok", reason


class Watchdog:
    """Turns heartbeat states into alerts.  A missing or stale heartbeat and
    an error status are critical and repeat (the notifier spaces the repeats);
    the paused states alert once per change at warning level; a return to
    health sends one recovery note."""

    def __init__(self, path: Path | str, stale_seconds: float, notifier: Notifier,
                 started: datetime) -> None:
        self._path, self._stale, self._notifier = Path(path), stale_seconds, notifier
        self._started = started
        self._last: str | None = None          # None until a heartbeat has been seen
        self._incident = 0

    def tick(self, now: datetime) -> bool:
        """Check once; returns True when the trader is healthy."""
        state, reason = _state(self._path, now, self._stale)
        starting = (state == "missing" and self._last is None
                    and (now - self._started).total_seconds() <= self._stale)
        if starting:                            # the trader may not have written one yet
            return False
        if state != self._last and state != "ok":
            self._incident += 1
        key = f"watchdog:{state}:{self._incident}"
        if state == "ok":
            if self._last not in (None, "ok"):
                self._notifier.send("info", "Trader recovered",
                                    f"{reason} Previous state: {self._last}.")
        elif state in PAUSED_STATES:
            if state != self._last:
                self._notifier.send("warning", f"Trader is {state.replace('_', ' ')}", reason,
                                    key=key)
        else:
            self._notifier.send("critical", f"Trader heartbeat {state}", reason, key=key)
        self._last = state
        return state == "ok"


def run(path: Path | str, stale_seconds: float, notifier: Notifier, *,
        interval: float = INTERVAL_SECONDS,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep, cycles: int | None = None) -> None:
    """Check every ``interval`` seconds, for ``cycles`` checks or for ever."""
    dog = Watchdog(path, stale_seconds, notifier, clock())
    done = 0
    while cycles is None or done < cycles:
        try:
            dog.tick(clock())
        except Exception:  # noqa: BLE001 - the watchdog itself must keep running
            log.exception("watchdog check failed")
        done += 1
        sleep(interval)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="book.watchdog", description=__doc__)
    parser.add_argument("--config", default=os.environ.get("BOOK_CONFIG", "config.yaml"))
    parser.add_argument("--once", action="store_true",
                        help="check once and exit 0 (healthy) or 1")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    config = load_config(args.config)
    runtime = os.environ.get("BOOK_RUNTIME_DIR") or config.paths.runtime()
    heartbeat = Path(runtime) / "heartbeat.json"
    stale = config.schedule.heartbeat_stale_seconds
    if args.once:
        healthy, reason = check_heartbeat(heartbeat, datetime.now(UTC), stale)
        print(reason)
        return 0 if healthy else 1
    run(heartbeat, stale, build_notifier())
    return 0


if __name__ == "__main__":
    sys.exit(main())
