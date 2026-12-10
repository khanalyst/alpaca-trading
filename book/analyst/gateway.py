"""The single door to a model.

Every job calls ``LLMGateway.call``.  It checks the daily budget first, times
the call, turns every failure into an audited outcome instead of an exception
(so one timeout cannot disable later calls), validates structured replies with
the job's strict validator, and appends exactly one audit row per attempt.

The budget counts what a call may have cost, not only what the provider says:
an attempt that reached the provider without a usable usage report (a failure,
a timeout, missing or impossible counts) is charged its worst case.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Mapping

from ..config import LLMConfig
from ..models import NEW_YORK
from .audit import AuditLog, canonical_json, storable
from .prompts import Template
from .providers import Provider, ProviderResult


@dataclass(frozen=True)
class CallOutcome:
    """Result of one attempt.  ``status`` is ok, error, timeout,
    refused_budget or invalid_output; ``data`` is the validated structured
    reply (only when ok and a validator was given); ``seq`` is the audit row."""

    status: str
    text: str
    data: Any
    seq: int

    @property
    def ok(self) -> bool:
        return self.status == "ok"


# ---- strict validation helpers shared by the jobs ----

def require_object(value: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    """A JSON object with exactly ``keys``: no missing and no extra members."""
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError(f"expected an object with exactly the keys {sorted(keys)}")
    return value


def require_bool(value: Any, name: str) -> bool:
    """A real JSON boolean.  The string "true" is not a boolean."""
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def require_text(value: Any, name: str, max_chars: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_chars:
        raise ValueError(f"{name} must be a non-empty string of at most {max_chars} characters")
    if storable(value) != value:
        raise ValueError(f"{name} holds a lone surrogate, which is not valid text")
    return value


def require_choice(value: Any, name: str, choices: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"{name} must be one of {list(choices)}")
    return value


def require_number(value: Any, name: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{name} must be a number in [{low}, {high}]")
    return float(value)


def require_int(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{name} must be an integer in [{low}, {high}]")
    return value


def _parse_reply(text: str) -> Any:
    """Strict JSON: no NaN or Infinity, and no object that repeats a key
    (``json.loads`` alone would silently keep the last value)."""
    def constant(token: str) -> Any:
        raise ValueError(f"non-finite number {token} in reply")

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        members = dict(pairs)
        if len(members) != len(pairs):
            raise ValueError("an object in the reply repeats a key")
        return members

    return json.loads(text, parse_constant=constant, object_pairs_hook=unique)


def _judge(stop: str, text: str, validate: Callable[[Any], Any] | None,
           ) -> tuple[str, str | None, Any]:
    """``(status, error, data)`` for a reply the provider returned."""
    if stop == "refusal":
        return "error", "the model declined to answer (refusal)", None
    if validate is None:
        if not text.strip():
            return "invalid_output", "empty reply", None
        return "ok", "reply was cut off at the output token cap" if stop == "length" else None, None
    try:
        if stop == "length":
            raise ValueError("reply was cut off at the output token cap")
        data = validate(_parse_reply(text))
        canonical_json(data)            # a decision the audit log cannot store is not valid
    except Exception as exc:   # noqa: BLE001 - any validation failure is audited
        return "invalid_output", f"{type(exc).__name__}: {exc}", None
    return "ok", None, data


def _raw_of(source: Any) -> Any:
    """The ``raw`` payload of a provider result or error, or None when reading
    it fails: a provider's attribute must not stop the call being audited."""
    try:
        return getattr(source, "raw", None)
    except Exception:   # noqa: BLE001 - any failure only loses the payload
        return None


def _json_safe(value: Any) -> Any:
    """``value`` when the audit log can store it as JSON, else its ``repr``
    under a marker key, so an odd provider payload never costs the audit row."""
    try:
        canonical_json(value)
    except (TypeError, ValueError, RecursionError):
        return {"unserialisable": repr(value)}
    return value


_MAX_TOKENS = 2 ** 62           # well inside SQLite's integer range


def _charged(reported: Any, worst_case: int, lowest: int) -> tuple[int, bool]:
    """The provider's token count (capped at ``_MAX_TOKENS``, so that the
    audit log can store it) and True when it is a usable report, else the
    worst case and False."""
    if isinstance(reported, int) and not isinstance(reported, bool) and reported >= lowest:
        return min(reported, _MAX_TOKENS), True
    return worst_case, False


def _describe(exc: BaseException) -> str:
    """``Type: message`` that is always storable, even for an exception whose
    ``str`` fails or holds a lone surrogate."""
    try:
        message = str(exc)
    except Exception:  # noqa: BLE001 - the description must not fail
        message = "(message could not be read)"
    return storable(f"{type(exc).__name__}: {message}")


class LLMGateway:
    """Budgeted, audited access to one provider."""

    def __init__(self, provider: Provider, audit: AuditLog, llm_config: LLMConfig,
                 clock: Callable[[], datetime],
                 timer: Callable[[], float] = time.monotonic) -> None:
        self.provider = provider
        self.audit = audit
        self.config = llm_config
        self._clock = clock
        self._timer = timer

    def now(self) -> datetime:
        """The gateway's clock, so jobs stamp records with the same time source."""
        return self._clock()

    def call(self, *, job: str, template: Template, payload: Mapping[str, Any],
             links: Mapping[str, Any], json_schema: Mapping[str, Any] | None = None,
             validate: Callable[[Any], Any] | None = None) -> CallOutcome:
        """Render ``template`` with ``payload``, call the model once and audit
        the attempt.  With ``validate`` the reply must be JSON that the
        validator accepts (it raises ``ValueError`` otherwise); nothing is
        coerced.  Never raises for a provider or validation failure, whatever
        the provider returns; ``links`` that cannot be stored are refused with
        ``ValueError`` before anything is spent."""
        config = self.config
        user = template.render(payload)
        max_output = template.max_output_tokens or config.max_output_tokens
        estimated_input = math.ceil((len(template.system) + len(user)) / 3)
        request = {"system": template.system, "user": user, "estimated_input_tokens": estimated_input,
                   "params": {"model": config.model, "max_output_tokens": max_output,
                              "timeout_seconds": config.timeout_seconds, "effort": template.effort,
                              "json_schema": json_schema}}
        canonical_json(dict(links))     # links that cannot be stored fail here, before any spend
        with self.audit.exclusive():    # budget check, call and audit row are one step
            now = self.now()
            record = dict(ts=now, job=job, template_id=template.id,
                          template_version=template.version, provider=self.provider.name,
                          model_requested=config.model, request=request, links=links)
            refusal = self._budget_refusal(now, estimated_input, max_output)
            if refusal:
                seq = self.audit.append(
                    **record, model_returned=None, response_text=None, response=None,
                    input_tokens=0, output_tokens=0, cost_usd=0.0, latency_ms=0,
                    status="refused_budget", error=refusal, decision=None)
                return CallOutcome("refused_budget", "", None, seq)

            started = self._timer()
            result: ProviderResult | None = None
            status, error, data, raw = "ok", None, None, None
            model: str | None = None
            text: str | None = None
            try:
                result = self.provider.complete(
                    system=template.system, user=user, model=config.model,
                    max_output_tokens=max_output, timeout_seconds=config.timeout_seconds,
                    json_schema=json_schema, effort=template.effort)
            except TimeoutError as exc:
                status, error = "timeout", _describe(exc)
            except Exception as exc:   # noqa: BLE001 - every provider failure becomes an audit row
                status, error, raw = "error", _describe(exc), _raw_of(exc)
            latency_ms = round((self._timer() - started) * 1000)

            # From here on nothing may raise on what the provider sent: the call is
            # spent, so whatever happens it leaves exactly one audit row.
            try:
                if result is not None:
                    raw = _raw_of(result)
                    try:
                        model = None if result.model is None else storable(str(result.model))
                        text = storable(result.text)
                        status, error, data = _judge(result.stop, text, validate)
                    except Exception as exc:   # noqa: BLE001 - an unreadable result is still audited
                        status, error = "error", f"unreadable provider result: {_describe(exc)}"
                # No prompt costs zero tokens: without a positive input count the whole
                # report is void.
                input_tokens, input_known = _charged(getattr(result, "input_tokens", None),
                                                     estimated_input, 1)
                output_tokens, output_known = _charged(
                    getattr(result, "output_tokens", None) if input_known else None, max_output, 0)
                if not output_known:
                    note = "usage not reported, charged the worst case"
                    error = f"{error}; {note}" if error else note
                cost = (input_tokens * config.input_usd_per_mtok
                        + output_tokens * config.output_usd_per_mtok) / 1_000_000
                seq = self.audit.append(
                    **record, model_returned=model, response_text=text, response=_json_safe(raw),
                    input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost,
                    latency_ms=latency_ms, status=status, error=error, decision=data)
            except Exception as exc:   # noqa: BLE001 - the attempt is audited as an error
                status, text, data = "error", None, None
                seq = self.audit.append(
                    **record, model_returned=None, response_text=None, response=None,
                    input_tokens=estimated_input, output_tokens=max_output,
                    cost_usd=(estimated_input * config.input_usd_per_mtok
                              + max_output * config.output_usd_per_mtok) / 1_000_000,
                    latency_ms=latency_ms, status=status,
                    error=f"the provider's answer could not be recorded ({_describe(exc)}); "
                          "charged the worst case", decision=None)
        return CallOutcome(status, text if status == "ok" else "", data, seq)

    def _budget_refusal(self, now: datetime, estimated_input: int, max_output: int) -> str | None:
        """Refuse when the worst case of this call would pass a daily limit,
        so the budget is a ceiling and not a line crossed by the last call."""
        config = self.config
        tokens, cost = self.audit.usage(now.astimezone(NEW_YORK).date())
        if tokens + estimated_input + max_output > config.daily_token_budget:
            return (f"daily token budget: {tokens} used, this call may need "
                    f"{estimated_input + max_output}, limit {config.daily_token_budget}")
        worst = (estimated_input * config.input_usd_per_mtok
                 + max_output * config.output_usd_per_mtok) / 1_000_000
        if cost + worst > config.daily_cost_budget_usd:
            return (f"daily cost budget: {cost:.4f} USD used, this call may cost {worst:.4f}, "
                    f"limit {config.daily_cost_budget_usd:.2f}")
        return None
