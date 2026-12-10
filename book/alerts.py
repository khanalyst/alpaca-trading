"""Operator alerts over ntfy, Telegram and a generic JSON webhook.

Alerting is observability, so it fails open: ``send`` never raises and returns
False when nothing could be delivered.  Every alert is also written to the log.
Secrets (tokens, and URLs that embed them) are read from the environment or
from ``<NAME>_FILE`` and are never logged.
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

from .interfaces import Notifier

log = logging.getLogger(__name__)

TITLE_PREFIX = "[paper book]"
_TIMEOUT_SECONDS = 10.0
_MAX_TEXT = 1900                       # inside Discord's 2000 and Telegram's 4096 limits
_LOG_LEVEL = {"info": logging.INFO, "warning": logging.WARNING, "critical": logging.CRITICAL}
_NTFY_PRIORITY = {"info": "default", "warning": "high", "critical": "urgent"}
_JSON = {"Content-Type": "application/json"}

Sender = Callable[[str, bytes, Mapping[str, str]], int]
Message = tuple[str, bytes, Mapping[str, str]]             # url, body, headers


def _http_post(url: str, data: bytes, headers: Mapping[str, str]) -> int:
    request = urllib.request.Request(url, data=data, headers=dict(headers), method="POST")
    with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:  # noqa: S310
        return int(response.status)


@dataclass(frozen=True)
class _Channel:
    name: str
    build: Callable[[str, str, str], Message]              # level, title, body -> message


def _ntfy(url: str) -> _Channel:
    def build(level: str, title: str, body: str) -> Message:
        headers = {"Title": title.encode("ascii", "replace").decode(),
                   "Priority": _NTFY_PRIORITY[level]}
        return url, (body or title).encode(), headers
    return _Channel("ntfy", build)


def _telegram(token: str, chat_id: str) -> _Channel:
    def build(level: str, title: str, body: str) -> Message:
        payload = {"chat_id": chat_id, "text": f"{title}\n{body}".strip()}
        return (f"https://api.telegram.org/bot{token}/sendMessage",
                json.dumps(payload).encode(), _JSON)
    return _Channel("telegram", build)


def _webhook(url: str) -> _Channel:
    def build(level: str, title: str, body: str) -> Message:
        text = f"{title}\n{body}".strip()
        # Slack reads "text", Discord reads "content"; each ignores the other.
        return url, json.dumps({"text": text, "content": text}).encode(), _JSON
    return _Channel("webhook", build)


def _log_alert(level: str, title: str, body: str) -> None:
    log.log(_LOG_LEVEL[level], "%s%s", title, f": {body}" if body else "")


class NullNotifier:
    """Used when no channel is configured: the alert goes to the log only."""

    def send(self, level: str, title: str, body: str = "", *, key: str | None = None) -> bool:
        level = level if level in _LOG_LEVEL else "warning"
        _log_alert(level, f"{TITLE_PREFIX} {title}", body)
        return True


class MultiNotifier:
    """Sends each alert to every configured channel.  A repeat of the same
    ``key`` inside the de-duplication window is logged and not sent again."""

    def __init__(self, channels: Sequence[_Channel], *, sender: Sender | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 dedupe_seconds: float = 1800.0) -> None:
        self._channels = tuple(channels)
        self._sender = sender or _http_post
        self._clock = clock
        self._dedupe_seconds = dedupe_seconds
        self._sent: dict[str, float] = {}

    @property
    def channel_names(self) -> tuple[str, ...]:
        return tuple(channel.name for channel in self._channels)

    def send(self, level: str, title: str, body: str = "", *, key: str | None = None) -> bool:
        """True when at least one channel took the alert (or it was a
        suppressed repeat).  Never raises."""
        try:
            level = level if level in _LOG_LEVEL else "warning"
            title, body = f"{TITLE_PREFIX} {title}", str(body)[:_MAX_TEXT]
            _log_alert(level, title, body)
            now = self._clock()
            if key is not None and now - self._sent.get(key, float("-inf")) < self._dedupe_seconds:
                return True
            delivered = False
            for channel in self._channels:
                delivered = self._deliver(channel, level, title, body) or delivered
            if delivered and key is not None:
                self._sent[key] = now
            return delivered
        except Exception as exc:  # noqa: BLE001 - alerting must never stop the caller
            log.warning("alert could not be sent (%s)", type(exc).__name__)
            return False

    def _deliver(self, channel: _Channel, level: str, title: str, body: str) -> bool:
        try:
            status = self._sender(*channel.build(level, title, body))
        except Exception as exc:  # noqa: BLE001 - the text of the error may hold the URL
            status = getattr(exc, "code", None) or type(exc).__name__
        if isinstance(status, int) and 200 <= status < 300:
            return True
        log.warning("alert channel %s failed (%s)", channel.name, status)
        return False


def _setting(env: Mapping[str, str], name: str) -> str:
    """Value of ``name``, or the content of the file named by ``<name>_FILE``."""
    value = (env.get(name) or "").strip()
    path = (env.get(f"{name}_FILE") or "").strip()
    if not value and path:
        try:
            value = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            log.warning("cannot read %s_FILE", name)
    return value


def _url(env: Mapping[str, str], name: str) -> str:
    value = _setting(env, name)
    if value and not value.lower().startswith(("https://", "http://")):
        log.warning("%s ignored: not an http(s) URL", name)
        return ""
    return value


def build_notifier(env: Mapping[str, str] = os.environ, *,
                   sender: Sender | None = None) -> Notifier:
    """Notifier over whichever of ``BOOK_ALERT_NTFY_URL``,
    ``BOOK_ALERT_TELEGRAM_TOKEN`` + ``BOOK_ALERT_TELEGRAM_CHAT_ID`` and
    ``BOOK_ALERT_WEBHOOK_URL`` are set; a ``NullNotifier`` when none is."""
    channels: list[_Channel] = []
    ntfy = _url(env, "BOOK_ALERT_NTFY_URL")
    if ntfy:
        channels.append(_ntfy(ntfy))
    token = _setting(env, "BOOK_ALERT_TELEGRAM_TOKEN")
    chat_id = _setting(env, "BOOK_ALERT_TELEGRAM_CHAT_ID")
    if token and chat_id:
        channels.append(_telegram(token, chat_id))
    elif token or chat_id:
        log.warning("Telegram alerts need both the token and the chat id; channel ignored")
    hook = _url(env, "BOOK_ALERT_WEBHOOK_URL")
    if hook:
        channels.append(_webhook(hook))
    return MultiNotifier(channels, sender=sender) if channels else NullNotifier()
