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
from .audit import AuditLog, removed_log, utc_iso
from .event_risk import FINAL_STATUSES, event_risk, load_verdicts, store_verdicts
from .gateway import LLMGateway
from .jobs import build_digest, review_trades, triage_events
from .packets import PacketError, load_packet
from .providers import ProviderError, build_provider

log = logging.getLogger(__name__)

JOBS = ("event_risk", "digest", "review", "triage")
_PACKET_KIND = {"event_risk": "decision", "digest": "close", "review": "close", "triage": "close"}
POLL_SECONDS = 30
LOOKBACK_DAYS = 5                   # the loop leaves older sessions to ``run --date`` and says so
DIGEST_BODY_CHARS = 1800            # under the notifier's own cut of 1,900 characters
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
    try:
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


# ---- the jobs ----

def _optional_decision(paths: AnalystPaths, session_date: str) -> dict[str, Any] | None:
    try:
        return load_packet(paths.outbox_dir / session_date / "decision.json", "decision", session_date)
    except PacketError as exc:
        log.warning("no usable decision packet for %s: %s", session_date, exc)
        return None


def _run_event_risk(packet: Mapping[str, Any], paths: AnalystPaths, gateway: LLMGateway,
                    notifier: Notifier) -> str:
    """Ask for the verdicts this session still lacks.  The job itself runs
    once, so decisions left without a final verdict (failed, invalid or over
    the cap) are reported to the operator, who can force a re-run for them."""
    session = packet["session_date"]
    settled = {verdict.decision_id for verdict in load_verdicts(paths.analyst_db, session)
               if verdict.status in FINAL_STATUSES}
    store_verdicts(paths.analyst_db, event_risk(packet, gateway=gateway, settled=settled))
    stored = load_verdicts(paths.analyst_db, session)
    atomic_write_json(paths.report(session, "event_risk.json"), {
        "schema": 1, "session_date": session, "observe_only": True,
        "note": "Recorded for later study. These verdicts never reach the trader.",
        "verdicts": [asdict(verdict) for verdict in stored]})
    unsettled = [verdict.status for verdict in stored if verdict.status not in FINAL_STATUSES]
    if unsettled:
        counts = ", ".join(f"{unsettled.count(status)} {status}" for status in sorted(set(unsettled)))
        notifier.send("warning", f"Event-risk verdicts missing for {session}",
                      f"{len(unsettled)} of {len(stored)} entry decision(s) have no final verdict "
                      f"({counts}). Retry only those with: python -m book.analyst run --date "
                      f"{session} --job event-risk --force", key=f"analyst-event-risk-open:{session}")
    return f"{len(stored)} verdict(s), {len(unsettled)} without a final verdict"


def _audit_warning(paths: AnalystPaths) -> str | None:
    """Why the audit log fails verification, or None when it is intact or not
    there yet.  A log that cannot be read at all counts as failed, and never
    stops the digest."""
    if removed_log(paths.audit_db):
        return "The LLM audit log is missing although its anchor file is still there."
    if not paths.audit_db.exists():
        return None
    try:
        ok, bad = AuditLog(paths.audit_db).verify_chain()
    except Exception as exc:   # noqa: BLE001 - the digest must not depend on the audit database
        log.exception("digest: the audit log could not be verified")
        return f"The LLM audit log could not be read for verification ({type(exc).__name__})."
    return None if ok else f"The LLM audit log's hash chain is broken at row {bad}."


def _run_digest(packet: Mapping[str, Any], paths: AnalystPaths, llm: LLMConfig,
                gateway: LLMGateway | None, notifier: Notifier) -> str:
    session = packet["session_date"]
    text = build_digest(_optional_decision(paths, session), packet,
                        gateway=gateway if llm.digest else None)
    warning = _audit_warning(paths)
    if warning:
        text += f"\n**WARNING: {warning}**\n"
        notifier.send("critical", "Analyst audit log failed verification", warning,
                      key=f"analyst-audit:{session}")
    path = paths.report(session, "digest.md")
    _write_text(path, text)
    note = f"\n[trimmed; full digest: {path}]"
    body = text if len(text) <= DIGEST_BODY_CHARS else text[:DIGEST_BODY_CHARS - len(note)] + note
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


_NO_DECISION = "+none"


def _decision_sha(paths: AnalystPaths, session_date: str) -> str:
    """Hash of the session's decision packet, or "none" while there is none."""
    try:
        return hashlib.sha256((paths.outbox_dir / session_date / "decision.json")
                              .read_bytes()).hexdigest()
    except OSError:
        return "none"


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
        runners["event_risk"] = lambda packet: _run_event_risk(packet, paths, gateway, notifier)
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
        if job == "digest":                     # the digest reads the decision packet too
            sha += "+" + _decision_sha(paths, session_date)
        previous = job_status(paths, job, session_date)
        # A digest built before the decision packet arrived is rebuilt once when it does.
        late_decision = (job == "digest" and previous is not None
                         and previous[1].endswith(_NO_DECISION) and not sha.endswith(_NO_DECISION))
        if previous and not force and not late_decision and (
                previous[0] != "bad_packet" or previous[1] == sha):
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


def _outbox_sessions(outbox_dir: Path, now: datetime) -> tuple[list[str], list[str]]:
    """Outbox session directories: those before the lookback window, and
    those inside it."""
    earliest = now.astimezone(NEW_YORK).date() - timedelta(days=LOOKBACK_DAYS)
    older: list[str] = []
    recent: list[str] = []
    for entry in outbox_dir.iterdir() if outbox_dir.is_dir() else ():
        try:
            if entry.is_dir():
                (recent if date.fromisoformat(entry.name) >= earliest else older).append(entry.name)
        except ValueError:
            continue
    return sorted(older), sorted(recent)


def recent_sessions(outbox_dir: Path, now: datetime) -> list[str]:
    """Outbox session directories from the last ``LOOKBACK_DAYS`` days."""
    return _outbox_sessions(outbox_dir, now)[1]


def overlooked_sessions(paths: AnalystPaths, now: datetime) -> list[str]:
    """Outbox sessions older than the window that the loop will not pick up,
    so the operator has to be told: those for which no job has ever run, and
    those whose close packet has no close job yet (the trader's catch-up can
    write it days after the decision packet was processed)."""
    older = _outbox_sessions(paths.outbox_dir, now)[0]
    if not older:
        return []
    with closing(_state_db(paths)) as db:
        seen = set(db.execute("SELECT job, session_date FROM job_runs").fetchall())
    close_jobs = [job for job, kind in _PACKET_KIND.items() if kind == "close"]

    def missed(session: str) -> bool:
        if not any(day == session for _, day in seen):
            return True
        return (paths.outbox_dir / session / "close.json").exists() and not any(
            (job, session) in seen for job in close_jobs)
    return [session for session in older if missed(session)]


def serve(*, paths: AnalystPaths, llm: LLMConfig, gateway: LLMGateway | None, notifier: Notifier,
          clock: Callable[[], datetime], stop: Callable[[], bool] = lambda: False,
          sleep: Callable[[float], None] = time.sleep) -> None:
    """Poll the outbox until ``stop()`` is true.  Nothing that happens inside
    one pass can end the loop."""
    log.info("analyst serving: outbox %s, reports under %s, LLM %s", paths.outbox_dir,
             paths.analyst_dir, "on" if gateway is not None else "off")
    reported: set[str] = set()          # overlooked sessions already announced by this process
    while not stop():
        try:
            now = clock()
            for session_date in recent_sessions(paths.outbox_dir, now):
                process_date(session_date, paths=paths, llm=llm, gateway=gateway,
                             notifier=notifier, clock=clock)
            overlooked = [day for day in overlooked_sessions(paths, now) if day not in reported]
            if overlooked:
                reported.update(overlooked)
                listed = ", ".join(overlooked[:10]) + (" and more" if len(overlooked) > 10 else "")
                log.warning("%d session(s) older than %d days were never processed: %s",
                            len(overlooked), LOOKBACK_DAYS, listed)
                notifier.send("warning", "Analyst left older sessions unprocessed",
                              f"{len(overlooked)} outbox session(s) are older than {LOOKBACK_DAYS} "
                              f"days and have no reports: {listed}. Run each with: python -m "
                              "book.analyst run --date YYYY-MM-DD",
                              key=f"analyst-overlooked:{overlooked[-1]}")
        except Exception:   # noqa: BLE001 - the loop must survive anything
            log.exception("analyst pass failed; continuing")
        sleep(POLL_SECONDS)
