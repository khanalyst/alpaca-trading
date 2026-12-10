"""Tier 3: a pre-registration registry for research hypotheses.

A hypothesis moves proposed -> registered -> tested, or is withdrawn before
it is tested.  Registering freezes the specification (its sha256 is stored)
and assigns the next LORD++ significance level; recording the result spends
that level, and so does withdrawing after registration (the level was handed
out, so the attempt counts as a test that found nothing).  Every test
therefore counts against one multiple-testing budget, whether the idea came
from the model, a human or a deterministic baseline grid, and the origins can
later be compared at equal budget.

The registry is an append-only, hash-chained event table; the current state is
a replay of its events.  Nothing here runs a test: a human does that and
reports the p-value.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from ..stats import LordPlusPlus
from .audit import ZERO_HASH, ChainedTable, HeadMoved, canonical_json, utc_iso
from .gateway import LLMGateway, require_choice, require_int, require_object, require_text
from .prompts import HYPOTHESES

ALPHA = 0.05
MAX_PROPOSALS = 5
# The state a hypothesis must be in for each event to follow (None: not yet known).
_FOLLOWS = {"proposed": (None,), "registered": ("proposed",), "tested": ("registered",),
            "withdrawn": ("proposed", "registered")}
_TEXT_LIMITS = {"family": 80, "title": 200, "mechanism": 1500, "universe": 500,
                "signal_definition": 1500, "data_required": 800, "test_design": 1500,
                "primary_metric": 200}
SPEC_KEYS = (*_TEXT_LIMITS, "expected_sign", "min_sample")
HYPOTHESES_SCHEMA = {
    "type": "object",
    "properties": {"hypotheses": {"type": "array", "items": {
        "type": "object",
        "properties": {**{key: {"type": "string"} for key in _TEXT_LIMITS},
                       "expected_sign": {"type": "string", "enum": ["positive", "negative"]},
                       "min_sample": {"type": "integer"}},
        "required": list(SPEC_KEYS),
        "additionalProperties": False}}},
    "required": ["hypotheses"],
    "additionalProperties": False,
}


class HypothesisError(ValueError):
    """The requested registry step is not allowed or its input is invalid."""


def validate_spec(data: Any) -> dict[str, Any]:
    """Strict check of one hypothesis specification."""
    data = require_object(data, SPEC_KEYS)
    spec: dict[str, Any] = {key: require_text(data[key], key, limit)
                            for key, limit in _TEXT_LIMITS.items()}
    spec["expected_sign"] = require_choice(data["expected_sign"], "expected_sign",
                                           ("positive", "negative"))
    spec["min_sample"] = require_int(data["min_sample"], "min_sample", 1, 10_000_000)
    return spec


def validate_proposals(data: Any) -> list[dict[str, Any]]:
    """Strict check of the model's reply: one to five valid specifications."""
    items = require_object(data, ("hypotheses",))["hypotheses"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_PROPOSALS:
        raise ValueError(f"hypotheses must be a list of 1 to {MAX_PROPOSALS} items")
    return [validate_spec(item) for item in items]


class HypothesisRegistry:
    """The hypothesis registry in ``<analyst_dir>/hypotheses.sqlite3``."""

    def __init__(self, path: Path | str, clock: Callable[[], datetime]) -> None:
        self._table = ChainedTable(path, "hypothesis_events", {
            "ts": "TEXT NOT NULL", "hypothesis_id": "TEXT NOT NULL", "event": "TEXT NOT NULL",
            "payload_json": "TEXT NOT NULL"})
        self._clock = clock

    def verify_chain(self) -> tuple[bool, int | None]:
        return self._table.verify_chain()

    def head(self) -> tuple[int, str]:
        return self._table.head()

    def _append(self, hypothesis_id: str, event: str, payload: Mapping[str, Any],
                head: tuple[int, str]) -> None:
        """Add an event, provided the registry still ends at ``head``, the
        point up to which the caller checked that the step is allowed."""
        try:
            self._table.append({"ts": utc_iso(self._clock()), "hypothesis_id": hypothesis_id,
                                "event": event, "payload_json": canonical_json(dict(payload))}, head)
        except HeadMoved as exc:
            raise HypothesisError("the registry changed while this command ran; run it again") from exc

    def _replay(self) -> tuple[dict[str, dict[str, Any]], LordPlusPlus, tuple[int, str]]:
        """Current state of every hypothesis, the LORD++ sequence so far and
        the head of the event table that state was read from."""
        ok, bad = self._table.verify_chain()
        if not ok:
            raise HypothesisError(f"the registry's hash chain is broken at row {bad}")
        items: dict[str, dict[str, Any]] = {}
        lord = LordPlusPlus(ALPHA)
        head = (0, ZERO_HASH)
        for row in self._table.rows():
            head = (row["seq"], row["row_hash"])
            payload = json.loads(row["payload_json"])
            item = items.get(row["hypothesis_id"])
            state = item["state"] if item else None
            if state not in _FOLLOWS.get(row["event"], ()):
                raise HypothesisError(f"the registry is corrupt: row {row['seq']} records "
                                      f"{row['event']!r} for a hypothesis that is {state}")
            if item is None:
                items[row["hypothesis_id"]] = {"id": row["hypothesis_id"], "state": "proposed",
                                               "proposed_at": row["ts"], **payload}
                continue
            if row["event"] == "withdrawn":
                if state == "registered":
                    lord.record(1.0)        # the level was handed out: the test is spent
                payload = {"withdrawn_from": state, "withdrawal_note": payload["note"]}
            elif row["event"] == "tested":
                lord.record(payload["p_value"])
                payload = {"result": payload}
            item.update(payload, state=row["event"])
        return items, lord, head

    def _add(self, spec: Mapping[str, Any], origin: str, audit_seq: int | None) -> str:
        items, _, head = self._replay()
        hypothesis_id = f"H{len(items) + 1:04d}"
        self._append(hypothesis_id, "proposed", {"origin": origin, "spec": dict(spec),
                                                 "audit_seq": audit_seq}, head)
        return hypothesis_id

    def propose(self, gateway: LLMGateway, context: Mapping[str, Any]) -> list[str]:
        """Ask the model for up to five hypotheses and store the valid reply
        as proposals with origin "llm".  Raises when the call or its
        validation fails; the attempt is in the audit log either way."""
        known = [item["spec"]["title"] for item in self._replay()[0].values()]
        outcome = gateway.call(
            job="hypotheses", template=HYPOTHESES, links={"registry": str(self._table.path.name)},
            payload={"context": {**context, "already_proposed": known},
                     "max_hypotheses": MAX_PROPOSALS},
            json_schema=HYPOTHESES_SCHEMA, validate=validate_proposals)
        if not outcome.ok:
            raise HypothesisError(f"the proposal call ended as {outcome.status} "
                                  f"(audit row {outcome.seq})")
        return [self._add(spec, "llm", outcome.seq) for spec in outcome.data]

    def add_manual(self, spec: Mapping[str, Any], origin: str) -> str:
        """Add a proposal from a human or from the deterministic baseline grid."""
        if origin not in ("human", "baseline_grid"):
            raise HypothesisError('origin must be "human" or "baseline_grid"')
        try:
            clean = validate_spec(dict(spec))
        except ValueError as exc:
            raise HypothesisError(f"invalid specification: {exc}") from exc
        return self._add(clean, origin, None)

    def _item(self, items: Mapping[str, dict[str, Any]], hypothesis_id: str) -> dict[str, Any]:
        if hypothesis_id not in items:
            raise HypothesisError(f"unknown hypothesis {hypothesis_id}")
        return items[hypothesis_id]

    def register(self, hypothesis_id: str) -> float:
        """Freeze the specification and assign the next LORD++ level, which is
        returned.  Only one hypothesis may await its result at a time, because
        the level after it depends on whether it is a discovery."""
        items, lord, head = self._replay()
        item = self._item(items, hypothesis_id)
        if item["state"] != "proposed":
            raise HypothesisError(f"{hypothesis_id} is {item['state']}, not proposed")
        waiting = [other["id"] for other in items.values() if other["state"] == "registered"]
        if waiting:
            raise HypothesisError(f"{waiting[0]} is registered and awaits its result; record or "
                                  "withdraw it first")
        level = lord.next_level()
        digest = hashlib.sha256(canonical_json(item["spec"]).encode("utf-8")).hexdigest()
        self._append(hypothesis_id, "registered", {
            "spec_sha256": digest, "level": level, "test_index": len(lord.p_values) + 1}, head)
        return level

    def record_result(self, hypothesis_id: str, p_value: float, effect: float, n: int,
                      note: str = "") -> bool:
        """Record the one result of a registered hypothesis and spend its
        level.  Returns True for a discovery (``p_value`` at or below the
        level).  Refused for an unregistered id and for a second result."""
        items, lord, head = self._replay()
        item = self._item(items, hypothesis_id)
        if item["state"] == "tested":
            raise HypothesisError(f"{hypothesis_id} already has a result; results are final")
        if item["state"] != "registered":
            raise HypothesisError(f"{hypothesis_id} is {item['state']}; register it before testing")
        for name, value in (("p_value", p_value), ("effect", effect)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise HypothesisError(f"{name} must be a finite number")
        if not 0.0 <= p_value <= 1.0:
            raise HypothesisError("p_value must be between 0 and 1")
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise HypothesisError("n must be a positive integer")
        level = lord.next_level()
        if not math.isclose(level, item["level"], rel_tol=1e-12, abs_tol=0.0):
            raise HypothesisError(f"{hypothesis_id}: the assigned level {item['level']} no longer "
                                  f"matches the sequence ({level})")
        reject = lord.record(float(p_value))
        self._append(hypothesis_id, "tested", {"p_value": float(p_value), "effect": float(effect),
                                               "n": n, "note": str(note), "level": level,
                                               "reject": reject}, head)
        return reject

    def withdraw(self, hypothesis_id: str, note: str = "") -> None:
        """Withdraw a hypothesis that has no result yet.  Withdrawing after
        registration spends the assigned level like a test that found nothing,
        so looking at the data and backing out cannot win the level back."""
        items, _, head = self._replay()
        item = self._item(items, hypothesis_id)
        if item["state"] not in ("proposed", "registered"):
            raise HypothesisError(f"{hypothesis_id} is {item['state']} and cannot be withdrawn")
        self._append(hypothesis_id, "withdrawn", {"note": str(note)}, head)

    def get(self, hypothesis_id: str) -> dict[str, Any]:
        return self._item(self._replay()[0], hypothesis_id)

    def entries(self) -> list[dict[str, Any]]:
        """Every hypothesis with its current state, in proposal order."""
        return list(self._replay()[0].values())

    def summary(self) -> dict[str, Any]:
        """Tests used (results recorded, and levels spent by a withdrawal after
        registration), discoveries and discovery rate overall and per origin."""
        items, lord, _ = self._replay()
        by_origin: dict[str, dict[str, Any]] = {}
        for item in items.values():
            row = by_origin.setdefault(item["origin"], {
                "proposed": 0, "awaiting_result": 0, "tests_used": 0, "discoveries": 0,
                "withdrawn": 0, "withdrawn_after_registration": 0})
            row["proposed"] += 1
            row["awaiting_result"] += item["state"] == "registered"
            spent = item.get("withdrawn_from") == "registered"
            row["tests_used"] += item["state"] == "tested" or spent
            row["discoveries"] += item["state"] == "tested" and item["result"]["reject"]
            row["withdrawn"] += item["state"] == "withdrawn"
            row["withdrawn_after_registration"] += spent
        for row in by_origin.values():
            row["discovery_rate"] = row["discoveries"] / row["tests_used"] if row["tests_used"] else None
        return {"alpha": ALPHA, "method": "LORD++",
                "tests_used": sum(row["tests_used"] for row in by_origin.values()),
                "discoveries": sum(row["discoveries"] for row in by_origin.values()),
                "next_level": lord.next_level(), "by_origin": by_origin}
