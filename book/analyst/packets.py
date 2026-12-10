"""Reading and validating outbox packets, the analyst's only input.

The trader writes ``decision.json`` and ``close.json`` atomically, so a file
is never torn; a packet can still be wrong (other schema, missing keys, numbers
that are not plain JSON), and a wrong packet is rejected whole rather than
half-processed.  Text is made storable once, here, so a lone surrogate in a
broker message or a headline cannot break a prompt, a report or a database
write further on.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .audit import storable

SCHEMA = 1
_DICTS = {
    "decision": ("account", "exposure_before", "exposure_after", "news"),
    "close": ("account", "exposure", "reconciliation", "schedule"),
}
_RECORD_LISTS = {
    "decision": ("sleeves", "decisions", "orders"),
    "close": ("orders", "opened_lots", "closed_lots", "open_lots", "events", "equity_tail"),
}
_TEXTS = ("session_date", "generated_at", "run_id", "risk_mode")


class PacketError(ValueError):
    """The packet is missing, unreadable or does not match the schema."""


def validate_packet(packet: Any, kind: str, session_date: str | None = None) -> dict[str, Any]:
    """Return ``packet`` when it is a schema-1 packet of ``kind`` (and, when
    given, of ``session_date``) with every required key of the right shape."""
    if not isinstance(packet, dict):
        raise PacketError("packet is not a JSON object")
    if packet.get("schema") != SCHEMA or isinstance(packet.get("schema"), bool):
        raise PacketError(f"unsupported schema {packet.get('schema')!r}")
    if packet.get("kind") != kind:
        raise PacketError(f"kind is {packet.get('kind')!r}, expected {kind!r}")
    for key in _TEXTS:
        if not isinstance(packet.get(key), str):
            raise PacketError(f"{key} is missing or not a string")
    try:
        date.fromisoformat(packet["session_date"])
    except ValueError as exc:
        raise PacketError(f"session_date {packet['session_date']!r} is not a date") from exc
    if session_date is not None and packet["session_date"] != session_date:
        raise PacketError(f"session_date {packet['session_date']} does not match {session_date}")
    try:
        datetime.fromisoformat(packet["generated_at"])
    except ValueError as exc:
        raise PacketError("generated_at is not an ISO timestamp") from exc
    for key in _DICTS[kind]:
        if not isinstance(packet.get(key), dict):
            raise PacketError(f"{key} is missing or not an object")
    for key in _RECORD_LISTS[kind]:
        items = packet.get(key)
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise PacketError(f"{key} is missing or not a list of objects")
    for decision in packet.get("decisions", []):
        for key in ("decision_id", "symbol", "sleeve", "action"):
            if not isinstance(decision.get(key), str):
                raise PacketError(f"a decision has no {key}")
    for lot in packet.get("closed_lots", []):
        if not isinstance(lot.get("lot_id"), str):
            raise PacketError("a closed lot has no lot_id")
    return packet


def _finite(token: str) -> float:
    """Packets carry plain JSON numbers: NaN, Infinity and overflowing
    literals are refused (they could not be stored in an audit row either)."""
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"non-finite number {token}")
    return value


def _storable_tree(value: Any) -> Any:
    if isinstance(value, str):
        return storable(value)
    if isinstance(value, list):
        return [_storable_tree(item) for item in value]
    if isinstance(value, dict):
        return {storable(key): _storable_tree(item) for key, item in value.items()}
    return value


def load_packet(path: Path | str, kind: str, session_date: str | None = None) -> dict[str, Any]:
    """Read and validate one packet file."""
    try:
        packet = _storable_tree(json.loads(Path(path).read_text(encoding="utf-8"),
                                           parse_float=_finite, parse_constant=_finite))
    except (OSError, ValueError) as exc:
        raise PacketError(f"{path}: cannot read ({exc})") from exc
    try:
        return validate_packet(packet, kind, session_date)
    except PacketError as exc:
        raise PacketError(f"{path}: {exc}") from exc
