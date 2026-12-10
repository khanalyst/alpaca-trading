"""Model providers behind one small protocol.

A provider makes exactly one plain completion request: a system prompt, one
user message and, optionally, a JSON schema for the reply.  No tools, no web
access, no conversation state, at most one SDK retry.  The API key and the
endpoint are passed in explicitly (never taken from the SDK's own environment
lookup), so the audited provider name always means the official host, and the
key is scrubbed from every error message, so it cannot reach the audit log.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from ..config import LLMConfig

KEY_ENV = "BOOK_LLM_API_KEY"
KEY_FILE_ENV = "BOOK_LLM_API_KEY_FILE"
ANTHROPIC_URL = "https://api.anthropic.com"
OPENAI_URL = "https://api.openai.com/v1"


class ProviderError(Exception):
    """The provider call failed.  The message is safe to store.  ``raw`` is
    the payload of an answer that arrived but could not be read, kept so the
    audit row of an answered (and possibly billed) call still holds it."""

    raw: Any = None


class ProviderTimeout(ProviderError, TimeoutError):
    """The provider did not answer within the timeout."""


@dataclass(frozen=True)
class ProviderResult:
    """One completion.  ``stop`` is "end", "length" (cut off at the output
    cap) or "refusal" (the model or a safety filter declined).  A token count
    is None when the provider did not report it."""

    text: str
    model: str
    input_tokens: int | None
    output_tokens: int | None
    raw: dict[str, Any] = field(default_factory=dict)
    stop: str = "end"


class Provider(Protocol):
    name: str

    def complete(self, *, system: str, user: str, model: str, max_output_tokens: int,
                 timeout_seconds: float, json_schema: Mapping[str, Any] | None = None,
                 effort: str | None = None) -> ProviderResult: ...


def _guarded(request: Callable[[], Any], *, sdk: Any, name: str, key: str,
             timeout_seconds: float) -> Any:
    """Run one SDK request and turn every failure into a ``ProviderError``
    whose message has the key removed.  Both SDKs share these class names."""
    try:
        return request()
    except sdk.APITimeoutError as exc:
        raise ProviderTimeout(f"{name} timeout after {timeout_seconds}s") from exc
    except sdk.APIStatusError as exc:
        message = f"{name} HTTP {exc.status_code}: {exc.message}"
    except sdk.APIConnectionError as exc:
        message = f"{name} connection error: {exc}"
    except Exception as exc:   # noqa: BLE001 - nothing may escape unscrubbed
        message = f"{name} {type(exc).__name__}: {exc}"
    raise ProviderError(message.replace(key, "[redacted]"))


def _read(response: Any, extract: Callable[[Any], ProviderResult], *, name: str,
          key: str) -> ProviderResult:
    """Turn an SDK response into a ``ProviderResult`` that carries the raw
    payload.  A response whose shape cannot be read raises a ``ProviderError``
    that still carries the payload."""
    raw = None
    try:
        raw = response.to_dict(mode="json")
        return replace(extract(response), raw=raw)
    except Exception as exc:   # noqa: BLE001 - an answered call must keep its payload
        error = ProviderError(f"{name} reply could not be read: {type(exc).__name__}: {exc}"
                              .replace(key, "[redacted]"))
        error.raw = raw
        raise error from exc


class AnthropicProvider:
    """Claude through the Messages API.  Structured replies use
    ``output_config.format`` (schemas must avoid numeric and length keywords,
    which the API does not support; the gateway's validator enforces those).
    Sampling parameters are not sent: current Claude models reject them.
    Server-side model fallbacks are deliberately not enabled, so the model
    that answers is the model that was requested and priced."""

    name = "anthropic"

    def __init__(self, api_key: str, *, http_client: Any = None) -> None:
        import anthropic                      # lazy: only the analyst process loads the SDK
        self._sdk = anthropic
        self._key = api_key
        self._client = anthropic.Anthropic(api_key=api_key, base_url=ANTHROPIC_URL, max_retries=1,
                                           http_client=http_client)

    def complete(self, *, system: str, user: str, model: str, max_output_tokens: int,
                 timeout_seconds: float, json_schema: Mapping[str, Any] | None = None,
                 effort: str | None = None) -> ProviderResult:
        output_config: dict[str, Any] = {}
        if effort is not None:
            output_config["effort"] = effort
        if json_schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": dict(json_schema)}
        extra = {"output_config": output_config} if output_config else {}
        message = _guarded(lambda: self._client.messages.create(
            model=model, max_tokens=max_output_tokens, system=system,
            messages=[{"role": "user", "content": user}], timeout=timeout_seconds, **extra),
            sdk=self._sdk, name=self.name, key=self._key, timeout_seconds=timeout_seconds)
        return _read(message, self._result, name=self.name, key=self._key)

    @staticmethod
    def _result(message: Any) -> ProviderResult:
        usage = message.usage
        input_tokens = (usage.input_tokens + (usage.cache_creation_input_tokens or 0)
                        + (usage.cache_read_input_tokens or 0))
        stop = {"refusal": "refusal", "max_tokens": "length"}.get(message.stop_reason or "", "end")
        text = "".join(block.text for block in message.content if block.type == "text")
        return ProviderResult(text=text, model=message.model, input_tokens=input_tokens,
                              output_tokens=usage.output_tokens, stop=stop)


class OpenAIProvider:
    """OpenAI through Chat Completions with strict JSON-schema replies.
    ``effort`` is sent as ``reasoning_effort``; pick a reasoning model."""

    name = "openai"

    def __init__(self, api_key: str, *, http_client: Any = None) -> None:
        import openai                         # lazy: only the analyst process loads the SDK
        self._sdk = openai
        self._key = api_key
        self._client = openai.OpenAI(api_key=api_key, base_url=OPENAI_URL, max_retries=1,
                                     http_client=http_client)
        # The SDK fills these from the environment when they are not given; the
        # book's key must not travel with an ambient organisation or project.
        self._client.organization = self._client.project = None

    def complete(self, *, system: str, user: str, model: str, max_output_tokens: int,
                 timeout_seconds: float, json_schema: Mapping[str, Any] | None = None,
                 effort: str | None = None) -> ProviderResult:
        extra: dict[str, Any] = {}
        if effort is not None:
            extra["reasoning_effort"] = effort
        if json_schema is not None:
            extra["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "reply", "strict": True, "schema": dict(json_schema)}}
        completion = _guarded(lambda: self._client.chat.completions.create(
            model=model, max_completion_tokens=max_output_tokens, timeout=timeout_seconds,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            **extra), sdk=self._sdk, name=self.name, key=self._key, timeout_seconds=timeout_seconds)
        return _read(completion, self._result, name=self.name, key=self._key)

    @staticmethod
    def _result(completion: Any) -> ProviderResult:
        choice = completion.choices[0]
        if choice.message.refusal or choice.finish_reason == "content_filter":
            stop = "refusal"
        else:
            stop = "length" if choice.finish_reason == "length" else "end"
        usage = completion.usage
        return ProviderResult(text=choice.message.content or "", model=completion.model,
                              input_tokens=usage.prompt_tokens if usage else None,
                              output_tokens=usage.completion_tokens if usage else None, stop=stop)


def read_api_key(env: Mapping[str, str]) -> str:
    """The LLM key from ``BOOK_LLM_API_KEY`` or the file named by
    ``BOOK_LLM_API_KEY_FILE``.  Raises ``ProviderError`` when neither is set."""
    key = env.get(KEY_ENV, "").strip()
    if not key and env.get(KEY_FILE_ENV):
        try:
            key = Path(env[KEY_FILE_ENV]).read_text(encoding="utf-8").strip()
        except UnicodeDecodeError:      # the decode error holds the file's bytes: do not chain it
            raise ProviderError(f"the file named by {KEY_FILE_ENV} is not UTF-8 text") from None
        except PermissionError:
            raise ProviderError(
                f"cannot read the file named by {KEY_FILE_ENV}: permission denied for user id "
                f"{os.getuid()}. Give that user read access to the host file, for example "
                "`sudo chgrp 10001 deploy/llm.key` and `chmod 640 deploy/llm.key`.") from None
    if not key:
        raise ProviderError(f"no LLM key: set {KEY_ENV} or {KEY_FILE_ENV}")
    return key


def build_provider(llm: LLMConfig, env: Mapping[str, str]) -> Provider:
    """The provider named by ``llm.provider``, holding the key from ``env``."""
    key = read_api_key(env)
    return OpenAIProvider(key) if llm.provider == "openai" else AnthropicProvider(key)
