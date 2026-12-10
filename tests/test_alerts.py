"""Alert tests: channel selection, payloads, de-duplication and secrecy."""

from __future__ import annotations

import json
import logging
import urllib.error

from book.alerts import TITLE_PREFIX, MultiNotifier, NullNotifier, build_notifier
from book.interfaces import Notifier

NTFY = "https://ntfy.example/topic-s3cr3t"
TOKEN, CHAT = "123456:AAtelegramSECRETtoken", "-100200300"
HOOK = "https://hooks.example/services/T000/B000/hookSECRET"
ALL = {"BOOK_ALERT_NTFY_URL": NTFY, "BOOK_ALERT_TELEGRAM_TOKEN": TOKEN,
       "BOOK_ALERT_TELEGRAM_CHAT_ID": CHAT, "BOOK_ALERT_WEBHOOK_URL": HOOK}


class Recorder:
    """Injectable sender: records every post and answers with a status."""

    def __init__(self, status: int = 200) -> None:
        self.posts: list[tuple[str, bytes, dict]] = []
        self.status = status
        self.fail_hosts: dict[str, Exception] = {}

    def __call__(self, url, data, headers) -> int:
        self.posts.append((url, data, dict(headers)))
        for host, error in self.fail_hosts.items():
            if host in url:
                raise error
        return self.status


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_nothing_configured_gives_a_null_notifier(caplog):
    caplog.set_level(logging.INFO)
    notifier = build_notifier({})
    assert isinstance(notifier, NullNotifier) and isinstance(notifier, Notifier)
    assert notifier.send("warning", "Feed fell back", "SIP refused", key="feed") is True
    assert f"{TITLE_PREFIX} Feed fell back: SIP refused" in caplog.text
    assert caplog.records[-1].levelno == logging.WARNING


def test_each_channel_gets_its_own_payload():
    sender = Recorder()
    notifier = build_notifier(ALL, sender=sender)
    assert isinstance(notifier, MultiNotifier) and isinstance(notifier, Notifier)
    assert notifier.channel_names == ("ntfy", "telegram", "webhook")
    assert notifier.send("critical", "Reconciliation mismatch", "SPY: journal 10, broker 7") is True

    (ntfy_url, ntfy_body, ntfy_headers), (tg_url, tg_body, tg_headers), (hook_url, hook_body, _) = \
        sender.posts
    assert ntfy_url == NTFY and ntfy_body == b"SPY: journal 10, broker 7"
    assert ntfy_headers == {"Title": "[paper book] Reconciliation mismatch", "Priority": "urgent"}
    assert tg_url == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert tg_headers == {"Content-Type": "application/json"}
    assert json.loads(tg_body) == {
        "chat_id": CHAT, "text": "[paper book] Reconciliation mismatch\nSPY: journal 10, broker 7"}
    text = "[paper book] Reconciliation mismatch\nSPY: journal 10, broker 7"
    assert hook_url == HOOK and json.loads(hook_body) == {"text": text, "content": text}

    sender.posts.clear()
    notifier.send("info", "Close run done")
    assert sender.posts[0][1] == b"[paper book] Close run done"       # no body: the title
    assert sender.posts[0][2]["Priority"] == "default"
    notifier.send("warning", "Trader paused – résumé", "x" * 5000)
    assert sender.posts[3][2] == {"Title": "[paper book] Trader paused ? r?sum?",
                                  "Priority": "high"}
    assert len(sender.posts[3][1]) == 1900                             # long bodies are clipped


def test_only_configured_channels_are_used(tmp_path):
    assert build_notifier({"BOOK_ALERT_WEBHOOK_URL": HOOK}).channel_names == ("webhook",)
    assert build_notifier({"BOOK_ALERT_NTFY_URL": NTFY}).channel_names == ("ntfy",)
    half = build_notifier({"BOOK_ALERT_TELEGRAM_TOKEN": TOKEN})
    assert isinstance(half, NullNotifier)                              # needs the chat id too
    assert isinstance(build_notifier({"BOOK_ALERT_WEBHOOK_URL": "file:///etc/passwd"}),
                      NullNotifier)

    for name, value in (("token", TOKEN), ("chat", CHAT), ("ntfy", NTFY + "\n")):
        (tmp_path / name).write_text(value)
    from_files = build_notifier({
        "BOOK_ALERT_TELEGRAM_TOKEN_FILE": str(tmp_path / "token"),
        "BOOK_ALERT_TELEGRAM_CHAT_ID_FILE": str(tmp_path / "chat"),
        "BOOK_ALERT_NTFY_URL_FILE": str(tmp_path / "ntfy"),
        "BOOK_ALERT_WEBHOOK_URL_FILE": str(tmp_path / "missing")}, sender=Recorder())
    assert from_files.channel_names == ("ntfy", "telegram")


def test_repeats_of_a_key_are_suppressed_inside_the_window():
    sender, clock = Recorder(), Clock()
    notifier = MultiNotifier(build_notifier(ALL)._channels[:1], sender=sender, clock=clock)
    assert notifier.send("critical", "Heartbeat stale", key="hb") is True
    clock.now += 1799
    assert notifier.send("critical", "Heartbeat stale", key="hb") is True    # suppressed
    assert notifier.send("critical", "Other problem", key="other") is True
    assert notifier.send("info", "No key") and notifier.send("info", "No key")
    assert len(sender.posts) == 4
    clock.now += 2
    notifier.send("critical", "Heartbeat stale", key="hb")                    # window over
    assert len(sender.posts) == 5


def test_send_never_raises_and_reports_failure(caplog):
    sender, clock = Recorder(), Clock()
    notifier = MultiNotifier(build_notifier(ALL)._channels, sender=sender, clock=clock)
    sender.fail_hosts = {"ntfy.example": TimeoutError(f"timed out talking to {NTFY}"),
                         "telegram": urllib.error.HTTPError(
                             f"https://api.telegram.org/bot{TOKEN}/x", 401, "Unauthorized", {},
                             None)}
    assert notifier.send("critical", "Partly delivered", key="k") is True    # the webhook worked
    assert "alert channel ntfy failed (TimeoutError)" in caplog.text
    assert "alert channel telegram failed (401)" in caplog.text

    sender.fail_hosts["hooks.example"] = OSError("network unreachable")
    assert notifier.send("critical", "Nothing delivered", key="down") is False
    sender.fail_hosts.clear()
    assert notifier.send("critical", "Nothing delivered", key="down") is True
    assert len(sender.posts) == 9                           # a failed send is not de-duplicated

    sender.status = 500
    assert notifier.send("warning", "Server error") is False
    assert notifier.send("nonsense-level", "Odd level") is False       # treated as a warning
    broken = MultiNotifier(build_notifier(ALL)._channels, sender=sender,
                           clock=lambda: 1 / 0)
    assert broken.send("info", "Clock broke") is False


def test_secrets_never_reach_the_log(caplog):
    caplog.set_level(logging.DEBUG)
    sender = Recorder()
    sender.fail_hosts = {"ntfy.example": RuntimeError(f"cannot reach {NTFY}"),
                         "telegram": RuntimeError(f"bad token {TOKEN}"),
                         "hooks.example": RuntimeError(f"bad hook {HOOK}")}
    notifier = build_notifier(ALL, sender=sender)
    assert notifier.send("critical", "Everything failed", "body") is False
    assert "Everything failed" in caplog.text
    for secret in (NTFY, TOKEN, HOOK, "s3cr3t", "hookSECRET"):
        assert secret not in caplog.text
    assert TOKEN not in repr(notifier) and HOOK not in repr(vars(notifier))


def test_default_sender_posts_with_a_timeout(monkeypatch):
    seen = {}

    class Response:
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

    def fake_urlopen(request, timeout):
        seen.update(url=request.full_url, method=request.get_method(), data=request.data,
                    title=request.get_header("Title"), timeout=timeout)
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    assert build_notifier({"BOOK_ALERT_NTFY_URL": NTFY}).send("info", "Hello", "world") is True
    assert seen == {"url": NTFY, "method": "POST", "data": b"world",
                    "title": "[paper book] Hello", "timeout": 10.0}
