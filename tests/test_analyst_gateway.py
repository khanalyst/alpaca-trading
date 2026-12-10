"""The gateway: budget, failure handling, strict validation, key hygiene."""

from __future__ import annotations

import dataclasses
import json
import logging
import math
from datetime import date, timedelta

import pytest

from book.analyst.audit import AuditLog
from book.analyst.event_risk import EVENT_RISK_SCHEMA, validate_verdict
from book.analyst.gateway import LLMGateway
from book.analyst.prompts import DIGEST_NOTES, EVENT_RISK
from book.analyst.providers import (AnthropicProvider, OpenAIProvider, ProviderError,
                                    ProviderResult, build_provider, read_api_key)
from tests.test_analyst_fixtures import (LLM, PASS, SESSION, VETO, FakeClock, FakeProvider,
                                         decision_packet, timeout)

SECRET = "sk-test-SECRET-0123456789"
LINKS = {"session_date": SESSION, "decision_id": "d1", "client_order_id": "bk-x", "lot_id": "l1"}


def _gateway(tmp_path, provider, llm=LLM) -> LLMGateway:
    return LLMGateway(provider, AuditLog(tmp_path / "audit.sqlite3"), llm, FakeClock(),
                      timer=iter(range(0, 1000, 2)).__next__)


def _risk_payload() -> dict:
    packet = decision_packet()
    return {"session_date": SESSION, "generated_at": packet["generated_at"],
            "decision": packet["decisions"][1], "news": packet["news"]["NVDA"]}


def _risk_call(gateway: LLMGateway):
    return gateway.call(job="event_risk", template=EVENT_RISK, payload=_risk_payload(),
                        links=LINKS, json_schema=EVENT_RISK_SCHEMA, validate=validate_verdict)


def test_ok_call_is_audited_in_full(tmp_path):
    provider = FakeProvider([VETO])
    gateway = _gateway(tmp_path, provider)
    outcome = _risk_call(gateway)
    assert outcome.ok and outcome.data == VETO and outcome.seq == 1
    row = gateway.audit.rows()[0]
    request = json.loads(row["request_json"])
    assert request["system"] == EVENT_RISK.system
    assert "NVDA reports earnings tomorrow" in request["user"]
    assert request["params"] == {"model": LLM.model, "max_output_tokens": LLM.max_output_tokens,
                                 "timeout_seconds": LLM.timeout_seconds, "effort": "low",
                                 "json_schema": EVENT_RISK_SCHEMA}
    assert (row["template_id"], row["template_version"]) == ("event_risk", EVENT_RISK.version)
    assert (row["provider"], row["model_requested"], row["model_returned"]) == ("fake", LLM.model,
                                                                               LLM.model)
    assert json.loads(row["response_text"]) == VETO
    assert json.loads(row["response_json"])["id"] == "fake"
    assert json.loads(row["decision_json"]) == VETO
    assert json.loads(row["links_json"]) == LINKS
    assert row["latency_ms"] == 2000 and row["status"] == "ok"
    expected = (row["input_tokens"] * LLM.input_usd_per_mtok
                + row["output_tokens"] * LLM.output_usd_per_mtok) / 1e6
    assert row["cost_usd"] == pytest.approx(expected) and row["cost_usd"] > 0
    assert provider.calls[0]["json_schema"] == EVENT_RISK_SCHEMA
    assert provider.calls[0]["timeout_seconds"] == LLM.timeout_seconds


def test_timeout_and_error_are_audited_and_do_not_disable_later_calls(tmp_path):
    gateway = _gateway(tmp_path, FakeProvider([timeout(), RuntimeError("boom"), PASS]))
    statuses = [_risk_call(gateway).status for _ in range(3)]
    assert statuses == ["timeout", "error", "ok"]
    rows = gateway.audit.rows()
    assert [row["status"] for row in rows] == statuses
    assert "fake timeout" in rows[0]["error"] and "boom" in rows[1]["error"]
    assert rows[0]["response_text"] is None and rows[0]["cost_usd"] == 0
    assert gateway.audit.verify_chain() == (True, None)


@pytest.mark.parametrize("reply", [
    {**VETO, "would_veto": "true"},                 # a string is not a boolean
    {**VETO, "would_veto": 1},
    {**VETO, "category": "vibes"},                  # unknown category
    {**VETO, "approve_order": True},                # extra key
    {key: value for key, value in VETO.items() if key != "confidence"},
    {**VETO, "confidence": 1.5},
    {**VETO, "confidence": True},
    {**VETO, "confidence": "0.9"},
    {**VETO, "rationale": "x" * 401},
    {**VETO, "rationale": ""},
    [VETO],
    "would_veto: true",                             # not JSON
    '```json\n{"would_veto": true}\n```',
    '{"would_veto": true, "category": "none", "confidence": NaN, "rationale": "x"}',
])
def test_strict_validation_marks_bad_replies_invalid(tmp_path, reply):
    gateway = _gateway(tmp_path, FakeProvider([reply]))
    outcome = _risk_call(gateway)
    assert outcome.status == "invalid_output" and outcome.data is None and outcome.text == ""
    row = gateway.audit.rows()[0]
    assert row["status"] == "invalid_output" and row["decision_json"] is None and row["error"]
    assert row["response_text"] is not None       # the raw reply is kept for review


def test_refusal_and_truncation(tmp_path):
    cut = ProviderResult(text='{"would_veto": tr', model="m", input_tokens=5, output_tokens=5,
                         stop="length")
    refused = ProviderResult(text="", model="m", input_tokens=5, output_tokens=0, stop="refusal")
    gateway = _gateway(tmp_path, FakeProvider([cut, refused, cut]))
    assert _risk_call(gateway).status == "invalid_output"
    assert _risk_call(gateway).status == "error"
    notes = gateway.call(job="digest", template=DIGEST_NOTES,
                         payload={"session_date": SESSION, "report": "r"}, links={})
    assert notes.ok and notes.text == cut.text     # free text survives a cut, with a note
    assert "cut off" in gateway.audit.rows()[2]["error"]


def test_awkward_replies_are_still_audited(tmp_path):
    """A lone surrogate, an empty reply and a crashing validator each leave a row."""
    def crash(data):
        raise KeyError("validator bug")
    gateway = _gateway(tmp_path, FakeProvider(["bad \ud83d text", "   ", PASS]))
    notes = dict(job="digest", template=DIGEST_NOTES, payload={"session_date": SESSION, "report": "r"},
                 links={})
    assert gateway.call(**notes).ok
    assert gateway.call(**notes).status == "invalid_output"
    assert gateway.call(**notes, validate=crash).status == "invalid_output"
    rows = gateway.audit.rows()
    assert rows[0]["response_text"] == "bad \\ud83d text"
    assert rows[1]["error"] == "empty reply" and "KeyError" in rows[2]["error"]
    assert gateway.audit.verify_chain() == (True, None)


def _worst_case() -> tuple[int, float]:
    """Token and cost ceiling the gateway assumes for one event-risk call."""
    chars = len(EVENT_RISK.system) + len(EVENT_RISK.render(_risk_payload()))
    estimate = math.ceil(chars / 3)
    return (estimate + LLM.max_output_tokens,
            (estimate * LLM.input_usd_per_mtok + LLM.max_output_tokens * LLM.output_usd_per_mtok) / 1e6)


@pytest.mark.parametrize("field, phrase", [("daily_token_budget", "daily token budget"),
                                           ("daily_cost_budget_usd", "daily cost budget")])
def test_budget_refusal_is_audited_and_returned(tmp_path, field, phrase):
    tokens, cost = _worst_case()
    limit = tokens + 50 if field == "daily_token_budget" else cost * 1.01
    llm = dataclasses.replace(LLM, **{field: limit})      # room for one worst-case call only
    provider = FakeProvider([PASS, PASS])
    gateway = _gateway(tmp_path, provider, llm)
    assert [_risk_call(gateway).status for _ in range(2)] == ["ok", "refused_budget"]
    assert len(provider.calls) == 1                     # a refused call never reaches the provider
    refused = gateway.audit.rows()[1]
    assert refused["status"] == "refused_budget" and phrase in refused["error"]
    assert refused["cost_usd"] == 0 and refused["response_text"] is None
    assert "NVDA" in refused["request_json"]            # the refused request is still on record
    used_tokens, used_cost = gateway.audit.usage(date(2026, 12, 10))
    assert 0 < used_tokens <= llm.daily_token_budget and 0 < used_cost <= llm.daily_cost_budget_usd


def test_budget_resets_on_the_next_new_york_day(tmp_path):
    llm = dataclasses.replace(LLM, daily_token_budget=_worst_case()[0] + 50)
    clock = FakeClock()
    gateway = LLMGateway(FakeProvider(default=PASS), AuditLog(tmp_path / "audit.sqlite3"), llm, clock)
    assert [_risk_call(gateway).status for _ in range(2)] == ["ok", "refused_budget"]
    clock.now += timedelta(days=1)
    assert _risk_call(gateway).status == "ok"


def test_key_never_reaches_audit_or_logs(tmp_path, caplog):
    """Even a failure whose own message quotes the key is stored scrubbed."""
    httpx = pytest.importorskip("httpx")
    pytest.importorskip("anthropic")

    def handler(request):
        raise RuntimeError(f"proxy rejected header x-api-key: {request.headers['x-api-key']}")

    caplog.set_level(logging.DEBUG)
    provider = AnthropicProvider(SECRET, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    provider._client = provider._client.with_options(max_retries=0)     # keep the test fast
    with pytest.raises(ProviderError) as raised:
        provider.complete(system="s", user="u", model="m", max_output_tokens=10, timeout_seconds=5)
    assert SECRET not in str(raised.value)
    gateway = _gateway(tmp_path, provider)
    assert _risk_call(gateway).status == "error"
    assert SECRET.encode() not in gateway.audit.path.read_bytes()
    ours = [record.getMessage() for record in caplog.records if record.name.startswith("book")]
    assert not any(SECRET in message for message in ours)


def test_read_api_key_from_env_or_file(tmp_path):
    secret_file = tmp_path / "key"
    secret_file.write_text(SECRET + "\n")
    assert read_api_key({"BOOK_LLM_API_KEY": f" {SECRET} "}) == SECRET
    assert read_api_key({"BOOK_LLM_API_KEY_FILE": str(secret_file)}) == SECRET
    with pytest.raises(ProviderError):
        read_api_key({})
    with pytest.raises(ProviderError):
        build_provider(LLM, {"ANTHROPIC_API_KEY": "must-not-be-used"})


# ---- real SDK request shapes, built against a mock transport (nothing is sent) ----

def _transport(seen: list, reply: dict, status: int = 200):
    httpx = pytest.importorskip("httpx")

    def handler(request):
        seen.append(request)
        return httpx.Response(status, json=reply)
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_anthropic_request_shape_and_parsing(tmp_path):
    pytest.importorskip("anthropic")
    seen: list = []
    reply = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
             "content": [{"type": "thinking", "thinking": "", "signature": "s"},
                         {"type": "text", "text": json.dumps(VETO)}],
             "stop_reason": "end_turn", "stop_sequence": None,
             "usage": {"input_tokens": 321, "output_tokens": 45}}
    provider = AnthropicProvider(SECRET, http_client=_transport(seen, reply))
    gateway = _gateway(tmp_path, provider)
    outcome = _risk_call(gateway)
    assert outcome.ok and outcome.data == VETO
    request = seen[0]
    body = json.loads(request.content)
    assert request.url.path == "/v1/messages" and request.headers["x-api-key"] == SECRET
    assert set(body) == {"model", "max_tokens", "system", "messages", "output_config"}
    assert body["model"] == "claude-opus-5-5" and body["max_tokens"] == LLM.max_output_tokens
    assert body["messages"] == [{"role": "user", "content": EVENT_RISK.render(_risk_payload())}]
    assert body["output_config"] == {"effort": "low", "format": {"type": "json_schema",
                                                                 "schema": EVENT_RISK_SCHEMA}}
    row = gateway.audit.rows()[0]
    assert (row["input_tokens"], row["output_tokens"]) == (321, 45)
    assert row["cost_usd"] == pytest.approx((321 * 4.0 + 45 * 20.0) / 1e6)
    assert json.loads(row["response_json"])["id"] == "msg_1"
    assert SECRET.encode() not in gateway.audit.path.read_bytes()


def test_anthropic_refusal_and_http_error(tmp_path):
    pytest.importorskip("anthropic")
    refusal = {"id": "msg_2", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
               "content": [], "stop_reason": "refusal", "stop_sequence": None,
               "usage": {"input_tokens": 10, "output_tokens": 0}}
    gateway = _gateway(tmp_path, AnthropicProvider(SECRET, http_client=_transport([], refusal)))
    assert _risk_call(gateway).status == "error"
    error = {"type": "error", "error": {"type": "authentication_error",
                                        "message": f"invalid x-api-key {SECRET}"}}
    seen: list = []
    gateway.provider = AnthropicProvider(SECRET, http_client=_transport(seen, error, status=401))
    assert _risk_call(gateway).status == "error"
    assert len(seen) == 1                               # a 401 is not retried
    rows = gateway.audit.rows()
    assert "refusal" in rows[0]["error"] and "HTTP 401" in rows[1]["error"]
    assert SECRET.encode() not in gateway.audit.path.read_bytes()


def test_openai_request_shape_and_parsing(tmp_path):
    pytest.importorskip("openai")
    seen: list = []
    reply = {"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "gpt-test",
             "choices": [{"index": 0, "finish_reason": "stop",
                          "message": {"role": "assistant", "content": json.dumps(PASS)}}],
             "usage": {"prompt_tokens": 200, "completion_tokens": 30, "total_tokens": 230}}
    provider = OpenAIProvider(SECRET, http_client=_transport(seen, reply))
    gateway = _gateway(tmp_path, provider, dataclasses.replace(LLM, provider="openai",
                                                               model="gpt-test"))
    outcome = _risk_call(gateway)
    assert outcome.ok and outcome.data == PASS
    body = json.loads(seen[0].content)
    assert seen[0].url.path.endswith("/chat/completions")
    assert [message["role"] for message in body["messages"]] == ["system", "user"]
    assert body["max_completion_tokens"] == LLM.max_output_tokens
    assert body["response_format"]["json_schema"] == {"name": "reply", "strict": True,
                                                      "schema": EVENT_RISK_SCHEMA}
    assert "tools" not in body and body["reasoning_effort"] == "low"
    row = gateway.audit.rows()[0]
    assert (row["input_tokens"], row["output_tokens"], row["model_returned"]) == (200, 30, "gpt-test")
