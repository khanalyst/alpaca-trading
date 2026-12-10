"""The analyst loop: watch the outbox, run each job once per session.

A new ``decision.json`` triggers the event-risk check; a new ``close.json``
triggers the digest, the trade review and log triage.  Reports are written to
``<analyst_dir>/reports/<date>/`` and the digest is sent to the operator.

This module reads outbox packets and nothing else of the trader's: it never
opens the journal and never imports the broker adapter, the runner or the
execution code.  Bad packets and failing jobs are logged and skipped; the loop
itself never stops for them.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..config import LLMConfig
from ..interfaces import Notifier
from ..models import NEW_YORK
from ..store import atomic_write_json
from .audit import AuditLog, utc_iso
from .event_risk import event_risk, load_verdicts, store_verdicts
from .gateway import LLMGateway
from .jobs import build_digest, review_trades, triage_events
from .packets import PacketError, load_packet
from .providers import ProviderError, build_provider

log = logging.getLogger(__name__)

JOBS = ("event_risk", "digest", "review", "triage")
_PACKET_KIND = {"event_risk": "decision", "digest": "close", "review": "close", "triage": "close"}
POLL_SECONDS = 30
LOOKBACK_DAYS = 5                   # the loop ignores older sessions; use ``run --date`` for those
DIGEST_BODY_CHARS = 3500
BROKER_ENV = ("ALPACA_API_KEY", "ALPACA_SECRET_KEY", "ALPACA_SECRETS_FILE")


@dataclass(frozen=True)
class AnalystPaths:
    """Where the analyst reads (``outbox_dir``) and writes (``analyst_dir``)."""

    outbox_dir: Path
    analyst_dir: Path

    @property
    def audit_db(self) -> Path:
        return self.analyst_dir / "audit.sqlite3"

    @property
    def analyst_db(self) -> Path:
        return self.analyst_dir / "analyst.sqlite3"

    @property
    def hypotheses_db(self) -> Path:
        return self.analyst_dir / "hypotheses.sqlite3"

    def report(self, session_date: str, name: str) -> Path:
        return self.analyst_dir / "reports" / session_date / name


def refuse_broker_credentials(env: Mapping[str, str]) -> None:
    """Keep the trust zones apart: the analyst must not even hold broker keys."""
    present = [name for name in BROKER_ENV if env.get(name)]
    if present:
        raise RuntimeError(f"the analyst must run without broker credentials; unset {', '.join(present)}")


def build_gateway(llm: LLMConfig, env: Mapping[str, str], paths: AnalystPaths,
                  clock: Callable[[], datetime]) -> LLMGateway | None:
    """The gateway, or None when the LLM is disabled or has no usable key (the
    deterministic reports are still produced then)."""
    if not llm.enabled:
        return None
    try:
        provider = build_provider(llm, env)
    except (ProviderError, OSError, ImportError) as exc:
        log.error("LLM enabled but unavailable, continuing without it: %s", exc)
        return None
    return LLMGateway(provider, AuditLog(paths.audit_db), llm, clock)


# ---- once-only job state (analyst.sqlite3, table job_runs) ----

def _state_db(paths: AnalystPaths) -> sqlite3.Connection:
    paths.analyst_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(paths.analyst_db, timeout=30)
    db.execute("CREATE TABLE IF NOT EXISTS job_runs (job TEXT NOT NULL, session_date TEXT NOT NULL, "
               "status TEXT NOT NULL, packet_sha256 TEXT NOT NULL, detail TEXT NOT NULL, "
               "finished_at TEXT NOT NULL, PRIMARY KEY (job, session_date))")
    return db


def job_status(paths: AnalystPaths, job: str, session_date: str) -> tuple[str, str] | None:
    """``(status, packet_sha256)`` of the last run of a job, if any."""
    with closing(_state_db(paths)) as db:
        return db.execute("SELECT status, packet_sha256 FROM job_runs WHERE job = ? AND session_date = ?",
                          (job, session_date)).fetchone()


def _record(paths: AnalystPaths, job: str, session_date: str, status: str, sha: str, detail: str,
            now: datetime) -> None:
    with closing(_state_db(paths)) as db, db:
        db.execute("INSERT OR REPLACE INTO job_runs VALUES (?, ?, ?, ?, ?, ?)",
                   (job, session_date, status, sha, detail[:500], utc_iso(now)))


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


# ---- the jobs ----

def _optional_decision(paths: AnalystPaths, session_date: str) -> dict[str, Any] | None:
    try:
        return load_packet(paths.outbox_dir / session_date / "decision.json", "decision", session_date)
    except PacketError as exc:
        log.warning("no usable decision packet for %s: %s", session_date, exc)
        return None


def _run_event_risk(packet: Mapping[str, Any], paths: AnalystPaths, gateway: LLMGateway) -> str:
    session = packet["session_date"]
    store_verdicts(paths.analyst_db, event_risk(packet, gateway=gateway))
    stored = load_verdicts(paths.analyst_db, session)
    atomic_write_json(paths.report(session, "event_risk.json"), {
        "schema": 1, "session_date": session, "observe_only": True,
        "note": "Recorded for later study. These verdicts never reach the trader.",
        "verdicts": [asdict(verdict) for verdict in stored]})
    return f"{len(stored)} verdict(s)"


def _run_digest(packet: Mapping[str, Any], paths: AnalystPaths, llm: LLMConfig,
                gateway: LLMGateway | None, notifier: Notifier) -> str:
    session = packet["session_date"]
    text = build_digest(_optional_decision(paths, session), packet,
                        gateway=gateway if llm.digest else None)
    if paths.audit_db.exists():
        ok, bad = AuditLog(paths.audit_db).verify_chain()
        if not ok:
            warning = f"The LLM audit log's hash chain is broken at row {bad}."
            text += f"\n**WARNING: {warning}**\n"
            notifier.send("critical", "Analyst audit log failed verification", warning,
                          key=f"analyst-audit:{session}")
    path = paths.report(session, "digest.md")
    _write_text(path, text)
    body = text if len(text) <= DIGEST_BODY_CHARS else (
        f"{text[:DIGEST_BODY_CHARS]}\n[trimmed; full digest: {path}]")
    notifier.send("info", f"Book digest {session}", body, key=f"analyst-digest:{session}")
    return str(path)


def _run_review(packet: Mapping[str, Any], paths: AnalystPaths, llm: LLMConfig,
                gateway: LLMGateway | None) -> str:
    session = packet["session_date"]
    entry_dates = {str(lot.get("entry_date")) for lot in packet["closed_lots"]}
    decisions = {day: found for day in sorted(entry_dates)
                 if (found := _optional_decision(paths, day)) is not None}
    text = review_trades(packet, decisions, gateway=gateway if llm.trade_review else None)
    if not text:
        return "no closed lots"
    _write_text(paths.report(session, "review.md"), text)
    return str(paths.report(session, "review.md"))


def _run_triage(packet: Mapping[str, Any], paths: AnalystPaths, llm: LLMConfig,
                gateway: LLMGateway | None) -> str:
    session = packet["session_date"]
    _write_text(paths.report(session, "triage.md"),
                triage_events(packet, gateway=gateway if llm.log_triage else None))
    return str(paths.report(session, "triage.md"))


def process_date(session_date: str, *, paths: AnalystPaths, llm: LLMConfig,
                 gateway: LLMGateway | None, notifier: Notifier, clock: Callable[[], datetime],
                 jobs: Sequence[str] = JOBS, force: bool = False) -> dict[str, str]:
    """Run the pending jobs of one session and return ``{job: status}``.

    Status is "done", "failed" (logged, alerted, not retried without
    ``force``), "bad_packet" (retried only when the file changes), "waiting"
    (its packet is not there yet) or "off" (event risk without an LLM)."""
    date.fromisoformat(session_date)
    runners: dict[str, Callable[[Mapping[str, Any]], str]] = {
        "digest": lambda packet: _run_digest(packet, paths, llm, gateway, notifier),
        "review": lambda packet: _run_review(packet, paths, llm, gateway),
        "triage": lambda packet: _run_triage(packet, paths, llm, gateway),
    }
    if gateway is not None and llm.event_risk_observe:
        runners["event_risk"] = lambda packet: _run_event_risk(packet, paths, gateway)
    results: dict[str, str] = {}
    for job in jobs:
        kind = _PACKET_KIND[job]
        path = paths.outbox_dir / session_date / f"{kind}.json"
        if job not in runners:
            results[job] = "off"
            continue
        try:
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            results[job] = "waiting"
            continue
        previous = job_status(paths, job, session_date)
        if previous and not force and (previous[0] != "bad_packet" or previous[1] == sha):
            results[job] = previous[0]
            continue
        try:
            packet = load_packet(path, kind, session_date)
        except PacketError as exc:
            log.error("skipping %s for %s: %s", job, session_date, exc)
            status, detail = "bad_packet", str(exc)
        else:
            try:
                status, detail = "done", runners[job](packet)
            except Exception as exc:   # noqa: BLE001 - one failing job must not stop the others
                log.exception("analyst job %s failed for %s", job, session_date)
                status, detail = "failed", f"{type(exc).__name__}: {exc}"
                notifier.send("warning", f"Analyst job {job} failed for {session_date}", detail,
                              key=f"analyst-{job}:{session_date}")
        _record(paths, job, session_date, status, sha, detail, clock())
        results[job] = status
    return results


def recent_sessions(outbox_dir: Path, now: datetime) -> list[str]:
    """Outbox session directories from the last ``LOOKBACK_DAYS`` days."""
    earliest = now.astimezone(NEW_YORK).date() - timedelta(days=LOOKBACK_DAYS)
    found = []
    for entry in outbox_dir.iterdir() if outbox_dir.is_dir() else ():
        try:
            if entry.is_dir() and date.fromisoformat(entry.name) >= earliest:
                found.append(entry.name)
        except ValueError:
            continue
    return sorted(found)


def serve(*, paths: AnalystPaths, llm: LLMConfig, gateway: LLMGateway | None, notifier: Notifier,
          clock: Callable[[], datetime], stop: Callable[[], bool] = lambda: False,
          sleep: Callable[[float], None] = time.sleep) -> None:
    """Poll the outbox until ``stop()`` is true.  Nothing that happens inside
    one pass can end the loop."""
    log.info("analyst serving: outbox %s, reports under %s, LLM %s", paths.outbox_dir,
             paths.analyst_dir, "on" if gateway is not None else "off")
    while not stop():
        try:
            for session_date in recent_sessions(paths.outbox_dir, clock()):
                process_date(session_date, paths=paths, llm=llm, gateway=gateway,
                             notifier=notifier, clock=clock)
        except Exception:   # noqa: BLE001 - the loop must survive anything
            log.exception("analyst pass failed; continuing")
        sleep(POLL_SECONDS)
