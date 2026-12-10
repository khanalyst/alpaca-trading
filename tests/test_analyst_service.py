"""The analyst service: once-only jobs, bad packets, isolation and the CLI."""

from __future__ import annotations

import ast
import dataclasses
import json
import logging
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from book.alerts import build_notifier
from book.analyst import cli, service
from book.analyst import event_risk as er
from book.analyst.audit import AuditLog
from book.analyst.gateway import LLMGateway
from book.analyst.service import (AnalystPaths, build_gateway, job_status, overlooked_sessions,
                                  process_date, recent_sessions, refuse_broker_credentials, serve)
from book.config import LLMConfig, load_config
from book.store import atomic_write_json
from tests.test_analyst_fixtures import (LLM, NOW, PASS, SESSION, SPEC, TRIAGE_OK, VETO, FakeClock,
                                         FakeProvider, close_packet, decision_packet, timeout)

REPO = Path(__file__).resolve().parents[1]


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str, str | None]] = []

    def send(self, level: str, title: str, body: str = "", *, key: str | None = None) -> bool:
        self.sent.append((level, title, body, key))
        return True


def _paths(tmp_path) -> AnalystPaths:
    return AnalystPaths(outbox_dir=tmp_path / "outbox", analyst_dir=tmp_path / "analyst")


def _write(paths: AnalystPaths, decision=True, close=True, session: str = SESSION) -> None:
    if decision:
        packet = decision_packet()
        packet["session_date"] = session
        atomic_write_json(paths.outbox_dir / session / "decision.json", packet)
    if close:
        packet = close_packet()
        packet["session_date"] = session
        atomic_write_json(paths.outbox_dir / session / "close.json", packet)


def _gateway(paths: AnalystPaths, script=None) -> LLMGateway:
    return LLMGateway(FakeProvider(script), AuditLog(paths.audit_db), LLM, FakeClock())


def _process(paths, gateway, notifier, llm=LLM, **options) -> dict[str, str]:
    return process_date(SESSION, paths=paths, llm=llm, gateway=gateway, notifier=notifier,
                        clock=FakeClock(), **options)


SCRIPT = [PASS, VETO, "Digest notes.", "Review notes.", TRIAGE_OK]


def test_full_session_writes_reports_and_sends_the_digest(tmp_path):
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths)
    gateway = _gateway(paths, list(SCRIPT))
    assert _process(paths, gateway, notifier) == {job: "done" for job in service.JOBS}
    reports = paths.analyst_dir / "reports" / SESSION
    assert sorted(item.name for item in reports.iterdir()) == [
        "digest.md", "event_risk.json", "review.md", "triage.md"]
    verdicts = json.loads((reports / "event_risk.json").read_text())
    assert verdicts["observe_only"] is True
    assert [(v["symbol"], v["status"], v["would_veto"]) for v in verdicts["verdicts"]] == [
        ("IWM", "no_data", False), ("SPY", "ok", False), ("NVDA", "ok", True)]
    digest = (reports / "digest.md").read_text()
    assert "Digest notes." in digest and "## Reconciliation" in digest
    assert "Review notes." in (reports / "review.md").read_text()
    assert "| 1 | broker |" in (reports / "triage.md").read_text()
    [(level, title, body, key)] = notifier.sent
    assert (level, title, key) == ("info", f"Book digest {SESSION}", f"analyst-digest:{SESSION}")
    assert body.startswith(digest[:1500]) and "## Needs attention" in body
    assert [row["job"] for row in gateway.audit.rows()] == ["event_risk", "event_risk", "digest",
                                                            "review", "triage"]
    assert gateway.audit.verify_chain() == (True, None)
    assert not list(tmp_path.rglob("*.tmp"))


def test_digest_is_sent_whole_when_short_and_trimmed_with_a_pointer_when_long(tmp_path, monkeypatch):
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths)
    _process(paths, None, notifier, llm=LLMConfig(), jobs=("digest",))
    path = paths.analyst_dir / "reports" / SESSION / "digest.md"
    text, body = path.read_text(), notifier.sent[0][2]
    note = f"\n[trimmed; full digest: {path}]"
    assert len(text) > service.DIGEST_BODY_CHARS and len(body) == service.DIGEST_BODY_CHARS
    assert body == text[:service.DIGEST_BODY_CHARS - len(note)] + note
    monkeypatch.setattr(service, "DIGEST_BODY_CHARS", len(text))
    _process(paths, None, notifier, llm=LLMConfig(), jobs=("digest",), force=True)
    assert notifier.sent[1][2] == text


def test_the_real_notifier_delivers_the_attention_block_and_the_pointer(tmp_path):
    """The notifier cuts every body at its own limit; what the operator must
    see, and the note that the text was trimmed, have to arrive all the same."""
    delivered: list[str] = []

    def sender(url, data, headers) -> int:
        delivered.append(json.loads(data)["text"])
        return 200
    notifier = build_notifier({"BOOK_ALERT_WEBHOOK_URL": "https://hooks.example.invalid/x"},
                              sender=sender)
    paths = _paths(tmp_path)
    _write(paths)
    assert _process(paths, None, notifier, llm=LLMConfig(), jobs=("digest",)) == {"digest": "done"}
    path = paths.analyst_dir / "reports" / SESSION / "digest.md"
    [text] = delivered
    assert len(path.read_text()) > len(text)            # the digest really was too long to send whole
    for expected in ["Reconciliation MISMATCH: XLE", "1 order(s) not filled in full: NVDA rejected",
                     "Missed sessions: 2026-11-27", "1 critical, 1 warning"]:
        assert expected in text, expected
    assert text.endswith(f"[trimmed; full digest: {path}]")


def test_each_job_runs_once_unless_forced(tmp_path):
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths)
    gateway = _gateway(paths, list(SCRIPT))
    _process(paths, gateway, notifier)
    calls = len(gateway.provider.calls)
    assert _process(paths, gateway, notifier) == {job: "done" for job in service.JOBS}
    assert len(gateway.provider.calls) == calls and len(notifier.sent) == 1
    gateway.provider.script = [VETO, PASS]          # a forced re-run does not even ask again
    assert _process(paths, gateway, notifier, jobs=("event_risk",), force=True) == {"event_risk": "done"}
    assert len(gateway.provider.calls) == calls
    stored = json.loads((paths.analyst_dir / "reports" / SESSION / "event_risk.json").read_text())
    assert {v["symbol"]: v["would_veto"] for v in stored["verdicts"]} == {
        "IWM": False, "SPY": False, "NVDA": True}
    assert len(notifier.sent) == 1


def test_failed_verdicts_are_reported_and_a_forced_rerun_asks_only_for_them(tmp_path):
    """The job runs once, so an outage at decision time must not pass in
    silence; the forced re-run then spends calls only where a verdict is open."""
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths, close=False)
    gateway = _gateway(paths, [PASS, timeout()])
    assert _process(paths, gateway, notifier, jobs=("event_risk",)) == {"event_risk": "done"}
    [(level, title, body, key)] = notifier.sent
    assert (level, key) == ("warning", f"analyst-event-risk-open:{SESSION}")
    assert "1 of 3 entry decision(s) have no final verdict (1 error)" in body
    assert f"run --date {SESSION} --job event-risk --force" in body
    assert _process(paths, gateway, notifier, jobs=("event_risk",)) == {"event_risk": "done"}
    assert len(gateway.provider.calls) == 2 and len(notifier.sent) == 1   # once only, no retry loop
    gateway.provider.script = [VETO]
    _process(paths, gateway, notifier, jobs=("event_risk",), force=True)
    rows = gateway.audit.rows()
    assert [(json.loads(row["links_json"])["decision_id"].split("/")[2], row["status"])
            for row in rows] == [("SPY", "ok"), ("NVDA", "timeout"), ("NVDA", "ok")]
    stored = {v.symbol: (v.status, v.would_veto, v.audit_seq)
              for v in er.load_verdicts(paths.analyst_db, SESSION)}
    assert stored == {"SPY": ("ok", False, 1), "NVDA": ("ok", True, 3), "IWM": ("no_data", False, None)}
    assert len(notifier.sent) == 1                      # nothing is open any more


def test_forced_rerun_reaches_the_decisions_the_call_cap_left_out(tmp_path, monkeypatch):
    monkeypatch.setattr(er, "MAX_EVENT_RISK_CALLS", 1)
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths, close=False)
    gateway = _gateway(paths)
    gateway.provider.default = PASS
    _process(paths, gateway, notifier, jobs=("event_risk",))
    assert "(1 not_evaluated)" in notifier.sent[0][2]
    _process(paths, gateway, notifier, jobs=("event_risk",), force=True)
    assert len(gateway.provider.calls) == 2
    assert {v.status for v in er.load_verdicts(paths.analyst_db, SESSION)} == {"ok", "no_data"}


def test_jobs_wait_for_their_packet(tmp_path):
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths, close=False)
    gateway = _gateway(paths, list(SCRIPT))
    assert _process(paths, gateway, notifier) == {
        "event_risk": "done", "digest": "waiting", "review": "waiting", "triage": "waiting"}
    assert notifier.sent == []
    _write(paths, decision=False)
    assert _process(paths, gateway, notifier) == {job: "done" for job in service.JOBS}
    assert len(gateway.provider.calls) == 5


def test_llm_off_still_produces_deterministic_reports(tmp_path):
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths)
    assert _process(paths, None, notifier, llm=LLMConfig()) == {
        "event_risk": "off", "digest": "done", "review": "done", "triage": "done"}
    digest = (paths.analyst_dir / "reports" / SESSION / "digest.md").read_text()
    assert "## Skipped trades" in digest and "switched off" in digest
    assert not paths.audit_db.exists() and len(notifier.sent) == 1
    assert not (paths.analyst_dir / "reports" / SESSION / "event_risk.json").exists()


def test_job_switches_keep_the_model_out_of_a_report(tmp_path):
    paths = _paths(tmp_path)
    _write(paths)
    llm = dataclasses.replace(LLM, digest=False, trade_review=False, log_triage=False,
                              event_risk_observe=False)
    gateway = _gateway(paths)
    assert _process(paths, gateway, FakeNotifier(), llm=llm)["event_risk"] == "off"
    assert gateway.provider.calls == []


@pytest.mark.parametrize("damage", [
    lambda p: p.update(schema=2),
    lambda p: p.update(schema=True),
    lambda p: p.update(kind="decision"),
    lambda p: p.pop("reconciliation"),
    lambda p: p.update(closed_lots="none"),
    lambda p: p.update(events=["text"]),
    lambda p: p.update(session_date="2026-12-09"),
    lambda p: p.update(closed_lots=[{"sleeve": "x"}]),
])
def test_bad_close_packet_is_skipped_logged_and_retried_only_when_it_changes(tmp_path, caplog, damage):
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths)
    bad = close_packet()
    damage(bad)
    atomic_write_json(paths.outbox_dir / SESSION / "close.json", bad)
    gateway = _gateway(paths, list(SCRIPT))
    with caplog.at_level(logging.ERROR, logger="book.analyst.service"):
        results = _process(paths, gateway, notifier)
    assert results == {"event_risk": "done", "digest": "bad_packet", "review": "bad_packet",
                       "triage": "bad_packet"}
    assert len(caplog.records) == 3 and "close.json" in caplog.text
    assert notifier.sent == [] and not (paths.analyst_dir / "reports" / SESSION / "digest.md").exists()
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="book.analyst.service"):
        assert _process(paths, gateway, notifier)["digest"] == "bad_packet"
    assert caplog.records == []                         # the same bad file is not reported again
    _write(paths, decision=False)                       # the trader rewrites a good packet
    assert _process(paths, gateway, notifier)["digest"] == "done"


def test_unreadable_and_bad_decision_packets(tmp_path):
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths)
    (paths.outbox_dir / SESSION / "decision.json").write_text("{ not json")
    gateway = _gateway(paths, ["Notes.", "Review.", TRIAGE_OK])
    results = _process(paths, gateway, notifier)
    assert results == {"event_risk": "bad_packet", "digest": "done", "review": "done", "triage": "done"}
    digest = (paths.analyst_dir / "reports" / SESSION / "digest.md").read_text()
    assert "WARNING: no decision packet was found" in digest
    broken = decision_packet()
    del broken["decisions"][0]["decision_id"]
    atomic_write_json(paths.outbox_dir / SESSION / "decision.json", broken)
    assert _process(paths, gateway, notifier)["event_risk"] == "bad_packet"


def _write_raw(paths: AnalystPaths, name: str, packet: dict, old: str, new: str) -> None:
    """Write a packet whose JSON text has ``old`` replaced by ``new`` (for
    text that ``json.dumps`` would not produce by itself)."""
    text = json.dumps(packet)
    assert old in text
    (paths.outbox_dir / SESSION).mkdir(parents=True, exist_ok=True)
    (paths.outbox_dir / SESSION / name).write_text(text.replace(old, new))


def test_lone_surrogates_in_packets_and_replies_do_not_lose_a_report(tmp_path):
    """A lone surrogate (here as a JSON escape) in a broker message, a
    headline or the model's reply once made every later write fail."""
    paths, notifier = _paths(tmp_path), FakeNotifier()
    close = close_packet()
    close["orders"][1]["reject_reason"] = "no shares SURROGATE"
    close["events"][1]["message"] = "rejected SURROGATE"
    decision = decision_packet()
    decision["news"]["SPY"][0]["headline"] = "Fed SURROGATE"
    _write_raw(paths, "close.json", close, "SURROGATE", "\\ud83d")
    _write_raw(paths, "decision.json", decision, "SURROGATE", "\\udc80")
    bad_verdict = json.dumps({**VETO, "rationale": "due [1] SURROGATE"}).replace("SURROGATE", "\\ud83d")
    gateway = _gateway(paths, [PASS, bad_verdict, "Notes \ud83d end.", "Review.", TRIAGE_OK])
    assert _process(paths, gateway, notifier) == {job: "done" for job in service.JOBS}
    reports = paths.analyst_dir / "reports" / SESSION
    assert "Notes \\ud83d end." in (reports / "digest.md").read_text()
    assert "reason: no shares \\ud83d" in (reports / "digest.md").read_text()
    assert "rejected \\ud83d" in (reports / "triage.md").read_text()
    verdicts = {v.symbol: v.status for v in er.load_verdicts(paths.analyst_db, SESSION)}
    assert verdicts == {"SPY": "ok", "NVDA": "invalid", "IWM": "no_data"}   # the valid one is kept
    sent = json.loads(gateway.audit.rows()[0]["request_json"])["user"]
    sent.encode("utf-8")                                # the prompt itself can be sent
    assert "Fed \\udc80" in sent and not list(tmp_path.rglob("*.tmp"))


def test_packets_with_numbers_that_are_not_plain_json_are_bad_packets(tmp_path):
    """NaN as a client_order_id once reached the audit links after a paid call."""
    paths, notifier = _paths(tmp_path), FakeNotifier()
    decision = decision_packet()
    decision["decisions"][1]["client_order_id"] = "NOT-A-NUMBER"
    gateway = _gateway(paths, [PASS, PASS])
    for literal in ("NaN", "-Infinity", "1e999"):
        _write_raw(paths, "decision.json", decision, '"NOT-A-NUMBER"', literal)
        assert _process(paths, gateway, notifier, jobs=("event_risk",)) == {"event_risk": "bad_packet"}
    assert gateway.provider.calls == [] and gateway.audit.rows() == []


def test_a_report_that_cannot_be_written_leaves_no_temp_file(tmp_path):
    target = tmp_path / "reports" / "digest.md"
    with pytest.raises(UnicodeEncodeError):
        service._write_text(target, "bad \ud83d")
    assert list(target.parent.iterdir()) == []
    service._write_text(target, "good")
    assert [item.name for item in target.parent.iterdir()] == ["digest.md"]


@pytest.mark.parametrize("llm_on", [False, True])
def test_unreadable_audit_log_does_not_stop_the_digest(tmp_path, monkeypatch, llm_on):
    """The deterministic digest must not depend on the audit database; a log
    that cannot be read is itself the critical finding."""
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths)
    gateway = None
    if llm_on:
        gateway = _gateway(paths, ["Digest notes."])

        def locked(self):
            raise sqlite3.OperationalError("database is locked")
        monkeypatch.setattr(AuditLog, "verify_chain", locked)
    else:
        paths.analyst_dir.mkdir(parents=True)
        paths.audit_db.write_text("this is not a database")
    llm = LLM if llm_on else LLMConfig()
    assert _process(paths, gateway, notifier, llm=llm, jobs=("digest",)) == {"digest": "done"}
    digest = (paths.analyst_dir / "reports" / SESSION / "digest.md").read_text()
    assert "## Reconciliation" in digest and ("Digest notes." in digest) is llm_on
    assert "WARNING: The LLM audit log could not be read for verification" in digest
    assert [(sent[0], sent[1]) for sent in notifier.sent] == [
        ("critical", "Analyst audit log failed verification"), ("info", f"Book digest {SESSION}")]


def test_a_truncated_audit_log_raises_the_critical_alert(tmp_path):
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths)
    gateway = _gateway(paths, list(SCRIPT))
    _process(paths, gateway, notifier, jobs=("event_risk",))
    with closing(sqlite3.connect(paths.audit_db)) as db:
        db.execute("DROP TRIGGER llm_calls_no_delete")
        db.execute("DELETE FROM llm_calls")             # which would also reset the day's budget
        db.commit()
    _process(paths, None, notifier, llm=LLMConfig(), jobs=("digest",))
    assert ("critical", "Analyst audit log failed verification") in [(s[0], s[1]) for s in notifier.sent]
    digest = paths.analyst_dir / "reports" / SESSION / "digest.md"
    assert "hash chain is broken at row 1" in digest.read_text()
    paths.audit_db.unlink()                             # removing the file is no way round it
    _process(paths, None, notifier, llm=LLMConfig(), jobs=("digest",), force=True)
    assert "audit log is missing although its anchor file is still there" in digest.read_text()
    env = {"BOOK_CONFIG": str(REPO / "config.yaml"), "BOOK_RUNTIME_DIR": str(tmp_path),
           "BOOK_ANALYST_DIR": str(paths.analyst_dir)}
    assert cli.main(["verify-audit"], env=env) == 1 and not paths.audit_db.exists()


def test_review_reads_the_entry_day_decision_packet_from_the_outbox(tmp_path):
    paths = _paths(tmp_path)
    _write(paths)
    entry = decision_packet()
    entry["session_date"] = "2026-12-07"
    entry["decisions"][0].update(symbol="QQQ", lot_id="20261207-etf_dip_buy-QQQ", reason="rsi_below",
                                 detail="Entered: RSI(2) 4.4 is below 10.")
    atomic_write_json(paths.outbox_dir / "2026-12-07" / "decision.json", entry)
    _process(paths, None, FakeNotifier(), llm=LLMConfig(), jobs=("review",))
    review = (paths.analyst_dir / "reports" / SESSION / "review.md").read_text()
    assert "Plan at entry: reason rsi_below" in review and "RSI(2) 4.4 is below 10." in review
    assert "the entry decision is not on file" not in review


def test_a_failing_job_is_recorded_alerted_and_does_not_stop_the_others(tmp_path, monkeypatch):
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths)

    def explode(*args, **kwargs):
        raise RuntimeError("triage bug")
    monkeypatch.setattr(service, "triage_events", explode)
    results = _process(paths, None, notifier, llm=LLMConfig())
    assert results == {"event_risk": "off", "digest": "done", "review": "done", "triage": "failed"}
    assert [(level, key) for level, _, _, key in notifier.sent] == [
        ("info", f"analyst-digest:{SESSION}"), ("warning", f"analyst-triage:{SESSION}")]
    assert job_status(paths, "triage", SESSION)[0] == "failed"
    assert _process(paths, None, notifier, llm=LLMConfig())["triage"] == "failed"   # no retry loop
    assert len(notifier.sent) == 2


def test_broken_audit_chain_raises_a_critical_alert(tmp_path):
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths)
    gateway = _gateway(paths, list(SCRIPT))
    _process(paths, gateway, notifier, jobs=("event_risk",))
    with closing(sqlite3.connect(paths.audit_db)) as db:
        db.execute("DROP TRIGGER llm_calls_no_update")
        db.execute("UPDATE llm_calls SET decision_json = NULL WHERE seq = 2")
        db.commit()
    _process(paths, gateway, notifier, jobs=("digest",))
    assert ("critical", "Analyst audit log failed verification") in [(s[0], s[1]) for s in notifier.sent]
    assert "hash chain is broken at row 2" in (
        paths.analyst_dir / "reports" / SESSION / "digest.md").read_text()


def test_serve_survives_bad_sessions_and_internal_errors(tmp_path, monkeypatch):
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths)
    _write(paths, session="2026-12-09")
    (paths.outbox_dir / "2026-12-09" / "close.json").write_text("garbage")
    (paths.outbox_dir / "notes").mkdir()
    _write(paths, session="2026-11-01")                 # older than the lookback: left to the operator
    assert recent_sessions(paths.outbox_dir, NOW) == ["2026-12-09", SESSION]
    assert recent_sessions(tmp_path / "missing", NOW) == []
    assert overlooked_sessions(paths, NOW) == ["2026-11-01"]
    real, passes, sleeps = service.process_date, [], []

    def flaky(session_date, **kwargs):
        passes.append(session_date)
        if len(passes) == 1:
            raise RuntimeError("unexpected")
        return real(session_date, **kwargs)
    monkeypatch.setattr(service, "process_date", flaky)
    gateway = _gateway(paths, [PASS, VETO] + list(SCRIPT))
    serve(paths=paths, llm=LLM, gateway=gateway, notifier=notifier, clock=lambda: NOW,
          stop=lambda: len(sleeps) >= 3, sleep=sleeps.append)
    assert sleeps == [service.POLL_SECONDS] * 3 and len(passes) == 5
    assert job_status(paths, "digest", SESSION)[0] == "done"
    assert job_status(paths, "digest", "2026-12-09")[0] == "bad_packet"
    assert job_status(paths, "event_risk", "2026-12-09")[0] == "done"
    assert job_status(paths, "digest", "2026-11-01") is None
    # The skipped session is announced once, not on every pass, and stops being
    # announced once the operator has run it.
    assert [(s[0], s[1]) for s in notifier.sent] == [
        ("info", f"Book digest {SESSION}"), ("warning", "Analyst left older sessions unprocessed")]
    assert "2026-11-01" in notifier.sent[1][2] and "run --date" in notifier.sent[1][2]
    real("2026-11-01", paths=paths, llm=LLMConfig(), gateway=None, notifier=FakeNotifier(),
         clock=FakeClock())
    assert overlooked_sessions(paths, NOW) == []


# ---- trust zones ----

FORBIDDEN = ("book.alpaca", "book.runner", "book.execution", "book.sim", "alpaca")


def test_importing_the_analyst_loads_no_trader_or_broker_code():
    code = ("import sys, book.analyst, book.analyst.cli, book.analyst.service, "
            "book.analyst.hypotheses, book.analyst.providers\n"
            f"bad = [m for m in sys.modules if m in {FORBIDDEN!r} or m.split('.')[0] == 'alpaca'\n"
            "       or m.split('.')[0] in ('anthropic', 'openai')]\n"
            "print(bad)\n")
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True,
                          check=True)
    assert done.stdout.strip() == "[]"                  # the LLM SDKs load only when a provider is built


def test_analyst_source_never_names_the_trader_internals():
    for path in sorted((REPO / "book" / "analyst").glob("*.py")):
        source = path.read_text()
        assert "journal.sqlite3" not in source, path      # the analyst never opens the journal
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                target = "." * node.level + (node.module or "")
                names = {alias.name for alias in node.names}
                assert target not in ("..alpaca", "..runner", "..execution", "..sim", "..outbox"), path
                assert not (target == "..store" and names != {"atomic_write_json"}), path
                assert not target.startswith("alpaca"), path
                if target in ("anthropic", "openai"):
                    assert path.name == "providers.py"
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] != "alpaca", path
                    if alias.name in ("anthropic", "openai"):
                        assert path.name == "providers.py", path


def test_broker_credentials_are_refused(tmp_path, capsys):
    refuse_broker_credentials({"BOOK_LLM_API_KEY": "k"})
    with pytest.raises(RuntimeError, match="ALPACA_SECRET_KEY"):
        refuse_broker_credentials({"ALPACA_SECRET_KEY": "x"})
    assert cli.main(["budget"], env={"ALPACA_API_KEY": "x", "BOOK_RUNTIME_DIR": str(tmp_path)}) == 2
    assert "without broker credentials" in capsys.readouterr().err


def test_build_gateway_off_or_without_a_key(tmp_path, caplog):
    paths = _paths(tmp_path)
    assert build_gateway(LLMConfig(), {"BOOK_LLM_API_KEY": "k"}, paths, FakeClock()) is None
    with caplog.at_level(logging.ERROR):
        assert build_gateway(LLM, {}, paths, FakeClock()) is None
    assert "continuing without it" in caplog.text and not paths.audit_db.exists()
    key_file = tmp_path / "key"
    key_file.write_bytes(b"\xff\xfe")                   # an unreadable key is one more key problem
    assert build_gateway(LLM, {"BOOK_LLM_API_KEY_FILE": str(key_file)}, paths, FakeClock()) is None


# ---- command line (repository config: LLM disabled, so nothing is called) ----

def _cli(tmp_path, capsys, *argv: str) -> tuple[int, str]:
    env = {"BOOK_CONFIG": str(REPO / "config.yaml"), "BOOK_RUNTIME_DIR": str(tmp_path / "runtime")}
    code = cli.main(list(argv), env=env)
    return code, capsys.readouterr().out


def test_cli_run_budget_verify_and_study(tmp_path, capsys):
    paths = AnalystPaths(tmp_path / "runtime" / "outbox", tmp_path / "runtime" / "analyst")
    _write(paths)
    code, out = _cli(tmp_path, capsys, "run", "--date", SESSION)
    assert code == 0 and json.loads(out) == {"event_risk": "off", "digest": "done", "review": "done",
                                             "triage": "done"}
    assert (paths.analyst_dir / "reports" / SESSION / "digest.md").exists()
    code, out = _cli(tmp_path, capsys, "run", "--date", SESSION, "--job", "triage", "--force")
    assert code == 0 and json.loads(out) == {"triage": "done"}
    code, out = _cli(tmp_path, capsys, "budget")
    assert code == 0 and "0 of 400000 tokens" in out
    code, out = _cli(tmp_path, capsys, "verify-audit")
    assert code == 0 and out.count("not created yet") == 2
    code, out = _cli(tmp_path, capsys, "event-risk-study")
    assert code == 0 and "Blocking is not implemented" in out
    (paths.outbox_dir / SESSION / "close.json").write_text("[]")
    assert _cli(tmp_path, capsys, "run", "--date", SESSION, "--job", "digest", "--force")[0] == 1
    assert _cli(tmp_path, capsys, "run", "--date", "tomorrow")[0] == 2
    assert not (REPO / "runtime").exists()


def test_cli_commands_that_only_read_create_no_database(tmp_path, capsys):
    code, out = _cli(tmp_path, capsys, "event-risk-study")
    assert code == 0 and "Verdicts recorded: 0" in out
    for action in (["list"], ["summary"], ["show", "H0001"]):
        code, out = _cli(tmp_path, capsys, "hypotheses", *action)
        assert code == 0 and "not created yet" in out
    assert _cli(tmp_path, capsys, "budget")[0] == 0
    assert not list((tmp_path / "runtime").rglob("*.sqlite3*"))
    assert _cli(tmp_path, capsys, "verify-audit")[1].count("not created yet") == 2


def test_cli_reports_an_unreadable_audit_database_without_a_traceback(tmp_path, capsys):
    analyst = tmp_path / "runtime" / "analyst"
    analyst.mkdir(parents=True)
    (analyst / "audit.sqlite3").write_text("this is not a database")
    code, out = _cli(tmp_path, capsys, "verify-audit")
    assert code == 1 and "audit log: BROKEN, cannot be read (DatabaseError" in out
    assert "hypothesis registry: not created yet" in out
    env = {"BOOK_CONFIG": str(REPO / "config.yaml"), "BOOK_RUNTIME_DIR": str(tmp_path / "runtime")}
    assert cli.main(["budget"], env=env) == 2
    assert "database problem (DatabaseError" in capsys.readouterr().err


def test_cli_analyst_dir_override():
    config = load_config(REPO / "config.yaml")
    paths = cli.resolve_paths(config, REPO / "config.yaml",
                              {"BOOK_RUNTIME_DIR": "/data/rt", "BOOK_ANALYST_DIR": "/vol/analyst"})
    assert (paths.outbox_dir, paths.analyst_dir) == (Path("/data/rt/outbox"), Path("/vol/analyst"))
    default = cli.resolve_paths(config, REPO / "config.yaml", {})
    assert default.analyst_dir == REPO / "runtime" / "analyst"


def test_cli_hypotheses_flow(tmp_path, capsys):
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(SPEC))
    code, out = _cli(tmp_path, capsys, "hypotheses", "add", "--file", str(spec_file), "--origin", "human")
    identifier, head = out.splitlines()
    assert (code, identifier) == (0, "H0001") and head.startswith("registry head: row 1, hash ")
    assert "H0001  proposed" in _cli(tmp_path, capsys, "hypotheses", "list")[1]
    assert "level 0.0" in _cli(tmp_path, capsys, "hypotheses", "register", "H0001")[1]
    assert json.loads(_cli(tmp_path, capsys, "hypotheses", "show", "H0001")[1])["state"] == "registered"
    code, out = _cli(tmp_path, capsys, "hypotheses", "record-result", "H0001", "--p-value", "0.5",
                     "--effect", "0.01", "--n", "250", "--note", "no effect")
    assert code == 0 and "no discovery" in out
    assert _cli(tmp_path, capsys, "hypotheses", "record-result", "H0001", "--p-value", "0.001",
                "--effect", "0.2", "--n", "250")[0] == 2            # a second result is refused
    summary = json.loads(_cli(tmp_path, capsys, "hypotheses", "summary")[1])
    assert summary["tests_used"] == 1 and summary["discoveries"] == 0
    assert _cli(tmp_path, capsys, "hypotheses", "propose")[0] == 2   # disabled in the repository config
    code, out = _cli(tmp_path, capsys, "verify-audit")
    assert code == 0 and "hypothesis registry: OK; 3 row(s)" in out


def test_a_decision_packet_arriving_after_the_digest_rebuilds_it_once(tmp_path):
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths, decision=False)
    llm = LLMConfig()
    assert _process(paths, None, notifier, llm=llm)["digest"] == "done"
    first = paths.report(SESSION, "digest.md").read_text()
    assert "no decision packet was found" in first
    _write(paths, close=False)
    assert _process(paths, None, notifier, llm=llm)["digest"] == "done"
    second = paths.report(SESSION, "digest.md").read_text()
    assert "no decision packet was found" not in second
    _process(paths, None, notifier, llm=llm)                 # nothing new: no third digest
    assert [title for _, title, _, _ in notifier.sent].count(f"Book digest {SESSION}") == 2


def test_a_close_packet_written_after_the_window_is_reported_as_overlooked(tmp_path):
    # The trader's catch-up can write close.json days after the loop ran the
    # event-risk job on that session's decision packet.
    paths = _paths(tmp_path)
    (paths.outbox_dir / "2026-11-01").mkdir(parents=True)
    (paths.outbox_dir / "2026-11-01" / "decision.json").write_text("{}")
    service._record(paths, "event_risk", "2026-11-01", "done", "sha", "", NOW)
    assert overlooked_sessions(paths, NOW) == []
    (paths.outbox_dir / "2026-11-01" / "close.json").write_text("{}")
    assert overlooked_sessions(paths, NOW) == ["2026-11-01"]
    service._record(paths, "digest", "2026-11-01", "done", "sha", "", NOW)
    assert overlooked_sessions(paths, NOW) == []
