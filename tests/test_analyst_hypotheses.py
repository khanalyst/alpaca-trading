"""The hypothesis registry: lifecycle, pre-registration and LORD++ accounting."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from book.analyst.audit import AuditLog
from book.analyst.gateway import LLMGateway
from book.analyst.hypotheses import HypothesisError, HypothesisRegistry, validate_proposals
from book.stats import LordPlusPlus
from tests.test_analyst_fixtures import LLM, SPEC, FakeClock, FakeProvider, timeout

def _spec(title: str) -> dict:
    return {**SPEC, "title": title}


def _registry(tmp_path) -> HypothesisRegistry:
    return HypothesisRegistry(tmp_path / "hypotheses.sqlite3", FakeClock())


def _gateway(tmp_path, script) -> LLMGateway:
    return LLMGateway(FakeProvider(script), AuditLog(tmp_path / "audit.sqlite3"), LLM, FakeClock())


def test_lifecycle_and_refusals(tmp_path):
    registry = _registry(tmp_path)
    first = registry.add_manual(SPEC, "human")
    second = registry.add_manual(_spec("Second idea"), "baseline_grid")
    assert (first, second) == ("H0001", "H0002")
    assert registry.get(first)["state"] == "proposed" and registry.get(first)["origin"] == "human"

    with pytest.raises(HypothesisError, match="register it before testing"):
        registry.record_result(first, 0.01, 0.5, 300)            # unregistered
    level = registry.register(first)
    assert level == pytest.approx(LordPlusPlus(0.05).next_level())
    item = registry.get(first)
    assert item["state"] == "registered" and item["test_index"] == 1 and len(item["spec_sha256"]) == 64
    with pytest.raises(HypothesisError, match="not proposed"):
        registry.register(first)
    with pytest.raises(HypothesisError, match="awaits its result"):
        registry.register(second)                                # one pending test at a time

    for bad in [dict(p_value=1.2, effect=0.1, n=10), dict(p_value="0.01", effect=0.1, n=10),
                dict(p_value=0.01, effect=float("nan"), n=10), dict(p_value=0.01, effect=0.1, n=0),
                dict(p_value=True, effect=0.1, n=10)]:
        with pytest.raises(HypothesisError):
            registry.record_result(first, **bad)
    assert registry.record_result(first, 0.0001, 0.4, 320, "clean run") is True
    tested = registry.get(first)
    assert tested["state"] == "tested" and tested["result"] == {
        "p_value": 0.0001, "effect": 0.4, "n": 320, "note": "clean run", "level": level,
        "reject": True}
    with pytest.raises(HypothesisError, match="already has a result"):
        registry.record_result(first, 0.9, 0.0, 320)             # no second result
    with pytest.raises(HypothesisError, match="cannot be withdrawn"):
        registry.withdraw(first)
    with pytest.raises(HypothesisError, match="unknown hypothesis"):
        registry.register("H9999")
    with pytest.raises(HypothesisError, match="origin"):
        registry.add_manual(SPEC, "llm")
    with pytest.raises(HypothesisError, match="invalid specification"):
        registry.add_manual({**SPEC, "min_sample": "200"}, "human")
    assert registry.verify_chain() == (True, None)


def test_lord_accounting_matches_the_reference_sequence(tmp_path):
    registry = _registry(tmp_path)
    reference = LordPlusPlus(0.05)
    p_values = [0.2, 0.0005, 0.03, 0.9, 0.00001, 0.004]
    outcomes = []
    for number, p_value in enumerate(p_values, start=1):
        hypothesis_id = registry.add_manual(_spec(f"Idea {number}"), "human" if number % 2 else "baseline_grid")
        level = registry.register(hypothesis_id)
        assert level == pytest.approx(reference.next_level(), rel=1e-12)
        outcomes.append(registry.record_result(hypothesis_id, p_value, 0.1, 100))
        assert outcomes[-1] is reference.record(p_value)
        assert registry.get(hypothesis_id)["test_index"] == number
    assert True in outcomes and False in outcomes
    summary = registry.summary()
    assert summary["tests_used"] == 6 and summary["discoveries"] == sum(outcomes)
    assert summary["next_level"] == pytest.approx(reference.next_level())
    human, grid = summary["by_origin"]["human"], summary["by_origin"]["baseline_grid"]
    assert human["tests_used"] == grid["tests_used"] == 3            # equal budget per origin
    assert human["discoveries"] == sum(outcomes[0::2]) and grid["discoveries"] == sum(outcomes[1::2])
    assert human["discovery_rate"] == pytest.approx(sum(outcomes[0::2]) / 3)
    # A fresh process sees the same state: it is a replay of the event table.
    assert _registry(tmp_path).summary() == summary


def test_withdrawal_after_registration_spends_the_level(tmp_path):
    """Registering hands out the level.  Backing out afterwards (perhaps after
    a look at the data) counts as a test that found nothing; otherwise the
    same level could be drawn again and again."""
    registry = _registry(tmp_path)
    reference = LordPlusPlus(0.05)
    first, second = registry.add_manual(SPEC, "human"), registry.add_manual(_spec("B"), "human")
    third = registry.add_manual(_spec("C"), "human")
    registry.withdraw(third, "duplicate")                # before registration: free
    assert registry.register(first) == pytest.approx(reference.next_level())
    registry.withdraw(first, "data unavailable")
    reference.record(1.0)
    assert registry.get(first)["withdrawn_from"] == "registered"
    with pytest.raises(HypothesisError):
        registry.record_result(first, 0.01, 0.1, 50)
    level = registry.register(second)
    assert level == pytest.approx(reference.next_level()) and level < LordPlusPlus(0.05).next_level()
    assert registry.get(second)["test_index"] == 2
    summary = registry.summary()
    row = summary["by_origin"]["human"]
    assert (row["proposed"], row["withdrawn"], row["withdrawn_after_registration"],
            row["awaiting_result"], row["tests_used"], row["discoveries"],
            row["discovery_rate"]) == (3, 2, 1, 1, 1, 0, 0.0)
    assert summary["tests_used"] == 1
    assert registry.record_result(second, 0.9, 0.0, 80) is reference.record(0.9)
    assert registry.summary()["next_level"] == pytest.approx(reference.next_level())


def test_a_step_checked_against_a_stale_registry_is_refused(tmp_path):
    """Two commands that both pass the state check must not both be stored:
    the second writer is told to run again.  The clock is the interleaving
    point (it is read between the check and the append)."""
    path = tmp_path / "hypotheses.sqlite3"
    other = HypothesisRegistry(path, FakeClock())
    hypothesis_id = other.add_manual(SPEC, "human")
    other.register(hypothesis_id)
    clock = FakeClock()

    def interleaved():
        if other.get(hypothesis_id)["state"] == "registered":
            assert other.record_result(hypothesis_id, 0.0001, 0.4, 300) is True
        return clock()
    racing = HypothesisRegistry(path, interleaved)
    with pytest.raises(HypothesisError, match="run it again"):
        racing.record_result(hypothesis_id, 0.9, 0.0, 300)
    assert racing.get(hypothesis_id)["result"]["p_value"] == 0.0001       # one result, the first
    assert racing.summary()["tests_used"] == 1

    def adding():
        if len(other.entries()) == 1:
            assert other.add_manual(_spec("Theirs"), "human") == "H0002"
        return clock()
    racing = HypothesisRegistry(path, adding)
    with pytest.raises(HypothesisError, match="run it again"):
        racing.add_manual(_spec("Mine"), "human")                         # would also have been H0002
    assert racing.add_manual(_spec("Mine"), "human") == "H0003"
    assert [item["spec"]["title"] for item in racing.entries()][1:] == ["Theirs", "Mine"]
    assert racing.verify_chain() == (True, None)


def test_a_second_result_written_around_the_registry_is_corruption(tmp_path):
    registry = _registry(tmp_path)
    hypothesis_id = registry.add_manual(SPEC, "human")
    registry.register(hypothesis_id)
    registry.record_result(hypothesis_id, 0.9, 0.0, 100)
    payload = dict(registry.get(hypothesis_id)["result"], p_value=0.0001, reject=True)
    registry._table.append({"ts": "2026-12-11T00:00:00.000000+00:00", "hypothesis_id": hypothesis_id,
                            "event": "tested", "payload_json": json.dumps(payload)})
    assert registry.verify_chain() == (True, None)       # a well-formed link, a forbidden step
    with pytest.raises(HypothesisError, match="corrupt: row 4"):
        registry.summary()


def test_deleting_the_last_result_does_not_reopen_the_test(tmp_path):
    registry = _registry(tmp_path)
    hypothesis_id = registry.add_manual(SPEC, "human")
    registry.register(hypothesis_id)
    assert registry.record_result(hypothesis_id, 0.9, 0.0, 100) is False
    with closing(sqlite3.connect(tmp_path / "hypotheses.sqlite3")) as db:
        db.execute("DROP TRIGGER hypothesis_events_no_delete")
        db.execute("DELETE FROM hypothesis_events WHERE seq = 3")
        db.commit()
    assert registry.verify_chain() == (False, 3)         # the anchor remembers the third event
    with pytest.raises(HypothesisError, match="hash chain is broken at row 3"):
        registry.record_result(hypothesis_id, 0.0001, 0.4, 100)


def test_llm_proposals_are_validated_stored_and_linked_to_the_audit_row(tmp_path):
    registry = _registry(tmp_path)
    registry.add_manual(_spec("Existing idea"), "human")
    gateway = _gateway(tmp_path, [{"hypotheses": [_spec("LLM one"), _spec("LLM two")]}])
    created = registry.propose(gateway, {"sleeves": ["dip_buy", "xs_reversal"]})
    assert created == ["H0002", "H0003"]
    item = registry.get("H0003")
    assert (item["origin"], item["state"], item["audit_seq"], item["spec"]["title"]) == (
        "llm", "proposed", 1, "LLM two")
    row = gateway.audit.rows()[0]
    assert row["job"] == "hypotheses" and row["status"] == "ok"
    request = json.loads(row["request_json"])
    assert "Existing idea" in request["user"] and request["params"]["max_output_tokens"] == 8000
    assert registry.summary()["tests_used"] == 0                     # proposing tests nothing


@pytest.mark.parametrize("reply", [
    {"hypotheses": [{**SPEC, "expected_sign": "up"}]},
    {"hypotheses": [{**SPEC, "min_sample": 12.5}]},
    {"hypotheses": [{**SPEC, "p_value": 0.01}]},                     # cannot smuggle in a result
    {"hypotheses": [{key: value for key, value in SPEC.items() if key != "mechanism"}]},
    {"hypotheses": [SPEC] * 6},
    {"hypotheses": []},
    timeout(),
])
def test_bad_proposal_replies_store_nothing(tmp_path, reply):
    registry = _registry(tmp_path)
    gateway = _gateway(tmp_path, [reply])
    with pytest.raises(HypothesisError, match="audit row 1"):
        registry.propose(gateway, {})
    assert registry.entries() == [] and len(gateway.audit.rows()) == 1


def test_validate_proposals_accepts_up_to_five():
    assert len(validate_proposals({"hypotheses": [SPEC] * 5})) == 5


def test_tampering_with_the_registry_is_detected(tmp_path):
    registry = _registry(tmp_path)
    hypothesis_id = registry.add_manual(SPEC, "human")
    registry.register(hypothesis_id)
    with closing(sqlite3.connect(tmp_path / "hypotheses.sqlite3")) as db:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            db.execute("DELETE FROM hypothesis_events")
        db.execute("DROP TRIGGER hypothesis_events_no_update")
        db.execute("UPDATE hypothesis_events SET payload_json = replace(payload_json, "
                   "'positive', 'negative') WHERE seq = 1")       # flip the sign after registering
        db.commit()
    assert registry.verify_chain() == (False, 1)
    with pytest.raises(HypothesisError, match="hash chain is broken"):
        registry.record_result(hypothesis_id, 0.01, -0.3, 100)
