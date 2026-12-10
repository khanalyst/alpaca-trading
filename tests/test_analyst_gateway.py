"""The gateway: budget, failure handling, strict validation, key hygiene."""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import threading
import time
from datetime import date, datetime, timedelta, timezone

import pytest

from book.analyst import providers
from book.analyst.audit import AuditLog
from book.analyst.event_risk import EVENT_RISK_SCHEMA, validate_verdict
from book.analyst.gateway import LLMGateway
from book.analyst.prompts import DIGEST_NOTES, EVENT_RISK
from book.analyst.providers import (AnthropicProvider, OpenAIProvider, ProviderError,
                                    ProviderResult, build_provider, read_api_key)
from tests.test_analyst_fixtures import (LLM, NOW, PASS, SESSION, VETO, FakeClock, FakeProvider,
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
    assert rows[0]["response_text"] is None
    assert gateway.audit.verify_chain() == (True, None)


class RawRaises(ProviderError):
    """A provider error whose ``raw`` payload cannot be read."""

    @property
    def raw(self):
        raise ValueError("SDK response body could not be decoded")


def test_an_error_whose_payload_cannot_be_read_is_still_audited(tmp_path):
    gateway = _gateway(tmp_path, FakeProvider([RawRaises("HTTP 500 after response")]))
    assert _risk_call(gateway).status == "error"
    rows = gateway.audit.rows()
    assert len(rows) == 1 and "HTTP 500 after response" in rows[0]["error"]
    assert gateway.audit.verify_chain() == (True, None)


def test_attempts_without_a_usage_report_are_charged_the_worst_case(tmp_path):
    """A failed or timed-out call may have been billed, and a provider that
    reports nothing, zero or a negative count must not empty the budget."""
    def reply(tokens_in, tokens_out):
        return ProviderResult(text=json.dumps(PASS), model="m", input_tokens=tokens_in,
                              output_tokens=tokens_out)
    gateway = _gateway(tmp_path, FakeProvider([timeout(), RuntimeError("boom"), reply(0, 0),
                                               reply(-500_000, -500_000), reply(None, None),
                                               reply(700, None), reply(True, 5), reply(700, 5)]))
    statuses = [_risk_call(gateway).status for _ in range(8)]
    assert statuses == ["timeout", "error"] + ["ok"] * 6
    rows = gateway.audit.rows()
    estimate, cost = _worst_case()
    estimate -= LLM.max_output_tokens
    worst = (estimate, LLM.max_output_tokens)
    charged = [(row["input_tokens"], row["output_tokens"]) for row in rows]
    assert charged == [worst] * 5 + [(700, LLM.max_output_tokens), worst, (700, 5)]
    assert all(row["cost_usd"] == pytest.approx(cost) for row in rows[:5])
    assert all("usage not reported, charged the worst case" in row["error"] for row in rows[:7])
    assert "fake timeout" in rows[0]["error"] and rows[7]["error"] is None
    tokens, spent = gateway.audit.usage(date(2026, 12, 10))
    assert tokens == sum(a + b for a, b in charged) and spent > 0


def test_silent_or_failing_provider_still_fills_the_budget(tmp_path):
    silent = ProviderResult(text=json.dumps(PASS), model="m", input_tokens=0, output_tokens=0)
    for name, default in [("silent", silent), ("down", timeout())]:
        llm = dataclasses.replace(LLM, daily_token_budget=3 * _worst_case()[0])
        provider = FakeProvider(default=default)
        gateway = LLMGateway(provider, AuditLog(tmp_path / f"{name}.sqlite3"), llm, FakeClock())
        statuses = [_risk_call(gateway).status for _ in range(10)]
        assert statuses[3:] == ["refused_budget"] * 7 and len(provider.calls) == 3
        assert gateway.audit.usage(date(2026, 12, 10))[0] <= llm.daily_token_budget


@pytest.mark.parametrize("result", [
    ProviderResult(text="notes", model="m", input_tokens=None, output_tokens=None),
    ProviderResult(text="notes", model="m", input_tokens=5, output_tokens=5, raw={"t": float("nan")}),
    ProviderResult(text="notes", model="m", input_tokens=5, output_tokens=5, raw={"t": NOW}),
    ProviderResult(text="notes", model="m", input_tokens=5, output_tokens=5, raw={"t": b"\xff"}),
    ProviderResult(text=None, model=None, input_tokens="many", output_tokens=5, raw=object()),
])
def test_an_answered_call_always_leaves_its_audit_row(tmp_path, result):
    """Whatever the provider hands back after the call was made, the gateway
    neither raises nor skips the row."""
    provider = FakeProvider([result])
    gateway = _gateway(tmp_path, provider)
    outcome = gateway.call(job="digest", template=DIGEST_NOTES,
                           payload={"session_date": SESSION, "report": "r"}, links={})
    [row] = gateway.audit.rows()
    assert outcome.seq == 1 and row["status"] == outcome.status and row["input_tokens"] > 0
    assert outcome.status == ("error" if result.text is None else "ok")
    stored = json.loads(row["response_json"])
    assert stored == result.raw or "unserialisable" in stored
    assert gateway.audit.verify_chain() == (True, None)


def test_links_that_cannot_be_stored_fail_before_any_spend(tmp_path):
    provider = FakeProvider([PASS])
    gateway = _gateway(tmp_path, provider)
    with pytest.raises(ValueError):
        gateway.call(job="event_risk", template=EVENT_RISK, payload=_risk_payload(),
                     links={**LINKS, "client_order_id": float("nan")})
    assert provider.calls == [] and gateway.audit.rows() == []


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
    # A repeated key: json.loads alone would silently keep the last value.
    '{"would_veto": true, "would_veto": false, "category": "none", "confidence": 0.5, "rationale": "x"}',
    '{"would_veto": true, "category": "none", "confidence": 7, "confidence": 0.5, "rationale": "x"}',
    # A lone surrogate, written as a JSON escape, is not text a report or a database can hold.
    '{"would_veto": true, "category": "earnings", "confidence": 0.5, "rationale": "due [1] \\ud83d"}',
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
    first = gateway.call(**notes)
    assert first.ok and first.text == "bad \\ud83d text"      # what the caller gets is writable text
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


def test_budget_day_is_the_new_york_day_not_the_utc_day(tmp_path):
    llm = dataclasses.replace(LLM, daily_token_budget=_worst_case()[0] + 50)
    clock = FakeClock(datetime(2026, 12, 10, 23, 30, tzinfo=timezone.utc))      # 18:30 New York
    gateway = LLMGateway(FakeProvider(default=PASS), AuditLog(tmp_path / "audit.sqlite3"), llm, clock)
    assert _risk_call(gateway).status == "ok"
    clock.now = datetime(2026, 12, 11, 1, 0, tzinfo=timezone.utc)      # 20:00 New York, same budget day
    assert _risk_call(gateway).status == "refused_budget"
    clock.now = datetime(2026, 12, 11, 5, 30, tzinfo=timezone.utc)     # 00:30 New York, the next one
    assert _risk_call(gateway).status == "ok"


def test_concurrent_callers_cannot_pass_the_budget_together(tmp_path):
    """The budget check and the audit row are one step: with room for one
    call, eight simultaneous callers get one call and seven refusals."""
    class SlowProvider(FakeProvider):
        def complete(self, **kwargs):
            time.sleep(0.05)
            return super().complete(**kwargs)

    llm = dataclasses.replace(LLM, daily_token_budget=_worst_case()[0] + 50)
    provider = SlowProvider(default=PASS)
    path = tmp_path / "audit.sqlite3"
    statuses: list[str] = []

    def work() -> None:        # each caller has its own gateway, as two processes would
        gateway = LLMGateway(provider, AuditLog(path), llm, FakeClock())
        statuses.append(_risk_call(gateway).status)
    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(statuses) == ["ok"] + ["refused_budget"] * 7 and len(provider.calls) == 1
    log = AuditLog(path)
    assert log.usage(date(2026, 12, 10))[0] <= llm.daily_token_budget
    assert len(log.rows()) == 8 and log.verify_chain() == (True, None)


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
    secret_file.write_bytes(b"\xff\xfe" + SECRET.encode())
    with pytest.raises(ProviderError, match="not UTF-8") as raised:
        read_api_key({"BOOK_LLM_API_KEY_FILE": str(secret_file)})
    assert raised.value.__cause__ is None and SECRET not in str(raised.value)
    with pytest.raises(ProviderError):
        build_provider(LLM, {"ANTHROPIC_API_KEY": "must-not-be-used"})


def test_an_unreadable_key_file_says_who_needs_read_access(tmp_path, monkeypatch):
    secret_file = tmp_path / "key"
    secret_file.write_text(SECRET)

    def denied(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(providers.Path, "read_text", denied)
    with pytest.raises(ProviderError, match="permission denied for user id .*chgrp 10001"):
        read_api_key({"BOOK_LLM_API_KEY_FILE": str(secret_file)})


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


def test_answered_but_unreadable_replies_keep_their_payload_and_are_charged(tmp_path):
    """A 200 reply the provider code cannot read is still an answered, possibly
    billed call: the audit row holds the payload and the budget is charged."""
    pytest.importorskip("openai")
    pytest.importorskip("anthropic")
    empty = {"id": "chatcmpl-2", "object": "chat.completion", "created": 1, "model": "gpt-test",
             "choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 500,
                                      "total_tokens": 1500}}
    no_usage = {"id": "chatcmpl-3", "object": "chat.completion", "created": 1, "model": "gpt-test",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": json.dumps(PASS)}}],
                "usage": None}
    odd = {"error": "upstream proxy says no"}
    gateway = _gateway(tmp_path, OpenAIProvider(SECRET, http_client=_transport([], empty)))
    assert _risk_call(gateway).status == "error"
    gateway.provider = OpenAIProvider(SECRET, http_client=_transport([], no_usage))
    assert _risk_call(gateway).status == "ok"
    gateway.provider = AnthropicProvider(SECRET, http_client=_transport([], odd))
    assert _risk_call(gateway).status == "error"
    first, second, third = gateway.audit.rows()
    assert "reply could not be read: IndexError" in first["error"]
    assert json.loads(first["response_json"])["usage"]["prompt_tokens"] == 1000
    assert json.loads(third["response_json"]) == odd and "could not be read" in third["error"]
    assert json.loads(second["response_json"])["id"] == "chatcmpl-3"
    assert second["error"] == "usage not reported, charged the worst case"
    for row in (first, second, third):
        assert row["output_tokens"] == LLM.max_output_tokens and row["cost_usd"] > 0
    assert SECRET.encode() not in gateway.audit.path.read_bytes()


def test_endpoint_and_identity_never_come_from_the_environment(tmp_path, monkeypatch):
    """A stray SDK variable must not send the book's key and prompts elsewhere."""
    pytest.importorskip("openai")
    pytest.importorskip("anthropic")
    for name, value in [("ANTHROPIC_BASE_URL", "https://other.example.invalid"),
                        ("ANTHROPIC_AUTH_TOKEN", "ambient-token"),
                        ("OPENAI_BASE_URL", "https://other.example.invalid/v1"),
                        ("OPENAI_ORG_ID", "org-ambient"), ("OPENAI_PROJECT_ID", "proj-ambient")]:
        monkeypatch.setenv(name, value)
    seen: list = []
    client = _transport(seen, {})
    for provider in (AnthropicProvider(SECRET, http_client=client),
                     OpenAIProvider(SECRET, http_client=client)):
        assert provider._client.max_retries == 1        # no SDK retries beyond one
        with pytest.raises(ProviderError):
            provider.complete(system="s", user="u", model="m", max_output_tokens=10,
                              timeout_seconds=5)
    anthropic_request, openai_request = seen
    assert str(anthropic_request.url) == "https://api.anthropic.com/v1/messages"
    assert str(openai_request.url) == "https://api.openai.com/v1/chat/completions"
    assert "authorization" not in anthropic_request.headers
    assert not {"openai-organization", "openai-project"} & set(openai_request.headers)


def test_anthropic_cache_tokens_count_as_input(tmp_path):
    pytest.importorskip("anthropic")
    reply = {"id": "msg_3", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
             "content": [{"type": "text", "text": json.dumps(PASS)}], "stop_reason": "end_turn",
             "stop_sequence": None,
             "usage": {"input_tokens": 100, "cache_creation_input_tokens": 30,
                       "cache_read_input_tokens": 7, "output_tokens": 9}}
    gateway = _gateway(tmp_path, AnthropicProvider(SECRET, http_client=_transport([], reply)))
    assert _risk_call(gateway).ok
    row = gateway.audit.rows()[0]
    assert (row["input_tokens"], row["output_tokens"]) == (137, 9)


class _Unprintable(Exception):
    def __str__(self) -> str:
        raise RuntimeError("str failed")


@pytest.mark.parametrize("result", [
    ProviderResult(text="notes", model="m", input_tokens=2**63, output_tokens=5),
    ProviderResult(text="notes", model="m", input_tokens=5, output_tokens=10**400),
    ProviderResult(text="notes", model="m\ud83d", input_tokens=5, output_tokens=5),
    _Unprintable(),
])
def test_odd_usage_counts_and_strings_still_leave_one_audit_row(tmp_path, result):
    provider = FakeProvider([result])
    gateway = _gateway(tmp_path, provider)
    outcome = gateway.call(job="digest", template=DIGEST_NOTES,
                           payload={"session_date": SESSION, "report": "r"}, links={})
    [row] = gateway.audit.rows()
    assert outcome.seq == 1 and row["status"] == outcome.status
    assert 0 < row["input_tokens"] <= 2**62 and 0 <= row["output_tokens"] <= 2**62
    assert gateway.audit.verify_chain() == (True, None)
