"""The single door to a model.

Every job calls ``LLMGateway.call``.  It checks the daily budget first, times
the call, turns every failure into an audited outcome instead of an exception
(so one timeout cannot disable later calls), validates structured replies with
the job's strict validator, and appends exactly one audit row per attempt.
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
from .audit import AuditLog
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


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite number {token} in reply")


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
        coerced.  Never raises for a provider or validation failure."""
        config = self.config
        user = template.render(payload)
        max_output = template.max_output_tokens or config.max_output_tokens
        estimated_input = math.ceil((len(template.system) + len(user)) / 3)
        request = {"system": template.system, "user": user, "estimated_input_tokens": estimated_input,
                   "params": {"model": config.model, "max_output_tokens": max_output,
                              "timeout_seconds": config.timeout_seconds, "effort": template.effort,
                              "json_schema": json_schema}}
        now = self.now()
        record = dict(ts=now, job=job, template_id=template.id, template_version=template.version,
                      provider=self.provider.name, model_requested=config.model, request=request,
                      links=links)

        refusal = self._budget_refusal(now, estimated_input, max_output)
        if refusal:
            seq = self.audit.append(**record, model_returned=None, response_text=None, response=None,
                                    input_tokens=0, output_tokens=0, cost_usd=0.0, latency_ms=0,
                                    status="refused_budget", error=refusal, decision=None)
            return CallOutcome("refused_budget", "", None, seq)

        started = self._timer()
        result: ProviderResult | None = None
        status, error, data = "ok", None, None
        try:
            result = self.provider.complete(
                system=template.system, user=user, model=config.model,
                max_output_tokens=max_output, timeout_seconds=config.timeout_seconds,
                json_schema=json_schema, effort=template.effort)
        except TimeoutError as exc:
            status, error = "timeout", f"{type(exc).__name__}: {exc}"
        except Exception as exc:   # noqa: BLE001 - every provider failure becomes an audit row
            status, error = "error", f"{type(exc).__name__}: {exc}"
        latency_ms = round((self._timer() - started) * 1000)

        if result is not None:
            if result.stop == "refusal":
                status, error = "error", "the model declined to answer (refusal)"
            elif validate is not None:
                try:
                    if result.stop == "length":
                        raise ValueError("reply was cut off at the output token cap")
                    data = validate(json.loads(result.text, parse_constant=_reject_constant))
                except Exception as exc:   # noqa: BLE001 - any validation failure is audited
                    status, error, data = "invalid_output", f"{type(exc).__name__}: {exc}", None
            elif not result.text.strip():
                status, error = "invalid_output", "empty reply"
            elif result.stop == "length":
                error = "reply was cut off at the output token cap"
        input_tokens = result.input_tokens if result else 0
        output_tokens = result.output_tokens if result else 0
        cost = (input_tokens * config.input_usd_per_mtok
                + output_tokens * config.output_usd_per_mtok) / 1_000_000
        seq = self.audit.append(
            **record, model_returned=result.model if result else None,
            response_text=result.text if result else None, response=result.raw if result else None,
            input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost,
            latency_ms=latency_ms, status=status, error=error, decision=data)
        text = result.text if result is not None and status == "ok" else ""
        return CallOutcome(status, text, data, seq)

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
