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

from book.analyst import cli, service
from book.analyst.audit import AuditLog
from book.analyst.gateway import LLMGateway
from book.analyst.service import (AnalystPaths, build_gateway, job_status, process_date,
                                  recent_sessions, refuse_broker_credentials, serve)
from book.config import LLMConfig, load_config
from book.store import atomic_write_json
from tests.test_analyst_fixtures import (LLM, NOW, PASS, SESSION, SPEC, TRIAGE_OK, VETO, FakeClock,
                                         FakeProvider, close_packet, decision_packet)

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
    assert body == digest                               # short enough to send whole
    assert [row["job"] for row in gateway.audit.rows()] == ["event_risk", "event_risk", "digest",
                                                            "review", "triage"]
    assert gateway.audit.verify_chain() == (True, None)
    assert not list(tmp_path.rglob("*.tmp"))


def test_long_digest_is_trimmed_for_the_notification(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DIGEST_BODY_CHARS", 400)
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths)
    _process(paths, None, notifier, llm=LLMConfig(), jobs=("digest",))
    path = paths.analyst_dir / "reports" / SESSION / "digest.md"
    body = notifier.sent[0][2]
    assert body == f"{path.read_text()[:400]}\n[trimmed; full digest: {path}]"


def test_each_job_runs_once_unless_forced(tmp_path):
    paths, notifier = _paths(tmp_path), FakeNotifier()
    _write(paths)
    gateway = _gateway(paths, list(SCRIPT))
    _process(paths, gateway, notifier)
    calls = len(gateway.provider.calls)
    assert _process(paths, gateway, notifier) == {job: "done" for job in service.JOBS}
    assert len(gateway.provider.calls) == calls and len(notifier.sent) == 1
    gateway.provider.script = [VETO, PASS]          # a forced re-run cannot re-roll a valid verdict
    assert _process(paths, gateway, notifier, jobs=("event_risk",), force=True) == {"event_risk": "done"}
    assert len(gateway.provider.calls) == calls + 2
    stored = json.loads((paths.analyst_dir / "reports" / SESSION / "event_risk.json").read_text())
    assert {v["symbol"]: v["would_veto"] for v in stored["verdicts"]} == {
        "IWM": False, "SPY": False, "NVDA": True}
    assert len(notifier.sent) == 1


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
    _write(paths, session="2026-11-01")                 # older than the lookback: ignored
    assert recent_sessions(paths.outbox_dir, NOW) == ["2026-12-09", SESSION]
    assert recent_sessions(tmp_path / "missing", NOW) == []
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
    assert [s[1] for s in notifier.sent] == [f"Book digest {SESSION}"]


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
    assert (code, out.strip()) == (0, "H0001")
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
