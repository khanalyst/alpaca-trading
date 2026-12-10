"""Tier 1 reports: the daily digest, the post-trade review and log triage.

Each report has a deterministic part built from the packets alone, which is
always produced, and a clearly labelled model-written part that is added only
when the gateway is available, within budget and the call succeeds.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Mapping, Sequence

from .gateway import LLMGateway, require_choice, require_int, require_object, require_text
from .prompts import DIGEST_NOTES, LOG_TRIAGE, TRADE_REVIEW, Template

log = logging.getLogger(__name__)

MAX_MODEL_TEXT_CHARS = 6000
MAX_REVIEW_LOTS = 30
MAX_TRIAGE_EVENTS = 40
TRIAGE_CATEGORIES = ("data", "broker", "risk", "schedule", "reconciliation", "other")
TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"index": {"type": "integer"},
                       "category": {"type": "string", "enum": list(TRIAGE_CATEGORIES)},
                       "likely_cause": {"type": "string"},
                       "operator_action": {"type": "string"}},
        "required": ["index", "category", "likely_cause", "operator_action"],
        "additionalProperties": False}}},
    "required": ["items"],
    "additionalProperties": False,
}


# ---- formatting ----

def _num(value: Any, pattern: str = "{:,.2f}") -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "n/a"
    return pattern.format(value)


def _bps(value: Any) -> str:
    return _num(value, "{:+.1f}")


def _cell(value: Any, limit: int = 200) -> str:
    """Text safe for one Markdown table cell or list line."""
    text = " ".join(str("" if value is None else value).split()).replace("|", "/")
    return text if len(text) <= limit else text[:limit] + "..."


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + " --- |" * len(headers)]
    lines += ["| " + " | ".join(_cell(item) for item in row) + " |" for row in rows]
    return lines


def _ratio(top: Any, bottom: Any) -> float | None:
    if "n/a" in (_num(top), _num(bottom)) or not bottom:
        return None
    return top / bottom


def _exposure(exposure: Mapping[str, Any], equity: Any) -> str:
    return ", ".join(f"{side} {_num(exposure.get(side))} "
                     f"({_num(_ratio(exposure.get(side), equity), '{:.1%}')} of equity)"
                     for side in ("long", "short"))


def _model_section(gateway: LLMGateway | None, heading: str, *, job: str, template: Template,
                   payload: Mapping[str, Any], links: Mapping[str, Any],
                   render: Callable[[Any], str] | None = None, **call: Any) -> str:
    """The model-written part of a report, or one line saying why it is absent.
    Never raises: a report must not be lost because the model part failed."""
    if gateway is None:
        return f"\n## {heading}\n\nNot available: the LLM part of this report is switched off.\n"
    try:
        outcome = gateway.call(job=job, template=template, payload=payload, links=links, **call)
    except Exception as exc:   # noqa: BLE001 - observability fails open
        log.exception("%s: the model call could not be completed", job)
        return f"\n## {heading}\n\nNot available: {type(exc).__name__} while calling the model.\n"
    if not outcome.ok:
        return (f"\n## {heading}\n\nNot available: the model call ended as "
                f"{outcome.status} (audit row {outcome.seq}).\n")
    body = render(outcome.data) if render else outcome.text.strip()[:MAX_MODEL_TEXT_CHARS]
    return (f"\n## {heading} (model-written, not verified)\n\n{body}\n\n"
            f"_Written by {gateway.config.model}, template {template.id} v{template.version}, "
            f"audit row {outcome.seq}. Check it against the figures above._\n")


# ---- daily digest ----

Packet = Mapping[str, Any]


def _flagged(close: Packet) -> list[Mapping[str, Any]]:
    return [e for e in close["events"] if e.get("level") in ("warning", "critical")]


def _unfilled(close: Packet) -> list[Mapping[str, Any]]:
    return [o for o in close["orders"] if o.get("filled_qty") != o.get("qty")]


def _mismatches(close: Packet) -> list[Mapping[str, Any]]:
    return [m for m in close["reconciliation"].get("mismatches") or [] if isinstance(m, dict)]


def _reconciled(close: Packet) -> bool:
    return close["reconciliation"].get("ok") is True and not _mismatches(close)


def _attention_section(decision: Packet | None, close: Packet) -> list[str]:
    """What the operator must look at.  It comes first so that it survives
    the trimming of the notification."""
    lines = []
    if decision is None:
        lines.append("- No decision packet for this session, so skipped trades are not explained. "
                     f"Once it is in the outbox, rebuild with `python -m book.analyst run --date "
                     f"{close['session_date']} --job digest --force`.")
    if not _reconciled(close):
        symbols = ", ".join(_cell(m.get("symbol")) for m in _mismatches(close))
        lines.append(f"- Reconciliation MISMATCH: {symbols or 'no symbols listed'}.")
    unfilled = _unfilled(close)
    if unfilled:
        lines.append(f"- {len(unfilled)} order(s) not filled in full: " + ", ".join(
            f"{_cell(o.get('symbol'))} {_cell(o.get('status'))}" for o in unfilled) + ".")
    missed = close["schedule"].get("missed_sessions") or []
    if missed:
        lines.append("- Missed sessions: " + ", ".join(_cell(day) for day in missed) + ".")
    levels = [e.get("level") for e in _flagged(close)]
    if levels:
        lines.append(f"- Events: {levels.count('critical')} critical, {levels.count('warning')} "
                     "warning (listed under Warnings).")
    return lines or ["Nothing."]


def _account_section(decision: Packet | None, close: Packet) -> list[str]:
    account = close["account"]
    equity, previous = account.get("equity"), account.get("last_equity")
    ratio = _ratio(equity, previous)
    change = _num(None if ratio is None else ratio - 1, "{:+.2%}")
    lines = [f"- Equity {_num(equity)} (previous close {_num(previous)}, change {change}), "
             f"cash {_num(account.get('cash'))}.",
             f"- Exposure after the close: {_exposure(close['exposure'], equity)}."]
    if decision is None:
        return lines + ["- WARNING: no decision packet was found for this session."]
    planned_equity = decision["account"].get("equity")
    return lines + [f"- Planned at the decision, before: "
                    f"{_exposure(decision['exposure_before'], planned_equity)}.",
                    f"- Planned at the decision, after: "
                    f"{_exposure(decision['exposure_after'], planned_equity)}."]


def _orders_section(decision: Packet | None, close: Packet) -> list[str]:
    orders = close["orders"]
    if not orders:
        return ["No orders."]
    lines = _table(
        ["Order", "Symbol", "Side", "Qty", "Filled", "Avg price", "Ref price", "Official close",
         "Slip vs ref (bps)", "Slip vs close (bps)", "Status"],
        [[o.get("client_order_id"), o.get("symbol"), o.get("side"), o.get("qty"),
          o.get("filled_qty"), _num(o.get("filled_avg_price")), _num(o.get("ref_price")),
          _num(o.get("official_close")), _bps(o.get("slippage_bps_vs_ref")),
          _bps(o.get("slippage_bps_vs_close")), o.get("status")] for o in orders])
    lines.append("")
    lines += [f"- Not filled in full: {_cell(o.get('symbol'))} {_cell(o.get('side'))} "
              f"{o.get('filled_qty')}/{o.get('qty')}, status {_cell(o.get('status'))}"
              + (f", reason: {_cell(o['reject_reason'])}" if o.get("reject_reason") else "")
              for o in _unfilled(close)]
    slips = [o["slippage_bps_vs_close"] for o in orders
             if _num(o.get("slippage_bps_vs_close")) != "n/a"]
    if slips:
        lines.append(f"- Mean slippage against the official close: {_bps(sum(slips) / len(slips))} "
                     f"bps over {len(slips)} filled order(s); positive is worse than the close.")
    return lines


def _opened_section(decision: Packet | None, close: Packet) -> list[str]:
    opened = close["opened_lots"]
    if not opened:
        return ["None."]
    return _table(["Lot", "Sleeve", "Symbol", "Side", "Qty", "Entry price"],
                  [[lot.get("lot_id"), lot.get("sleeve"), lot.get("symbol"), lot.get("side"),
                    lot.get("qty"), _num(lot.get("entry_price"))] for lot in opened])


def _closed_section(decision: Packet | None, close: Packet) -> list[str]:
    closed = close["closed_lots"]
    lines = ["None."]
    if closed:
        lines = _table(
            ["Lot", "Sleeve", "Symbol", "Side", "Qty", "Entry", "Exit", "Days", "Exit reason", "PnL",
             "PnL (bps)", "Benchmark (bps)", "Excess (bps)"],
            [[lot.get("lot_id"), lot.get("sleeve"), lot.get("symbol"), lot.get("side"), lot.get("qty"),
              _num(lot.get("entry_price")), _num(lot.get("exit_price")), lot.get("holding_days"),
              lot.get("exit_reason"), _num(lot.get("pnl")), _bps(lot.get("pnl_bps")),
              _bps(lot.get("benchmark_bps")), _bps(lot.get("excess_bps"))] for lot in closed])
        pnl = [lot["pnl"] for lot in closed if _num(lot.get("pnl")) != "n/a"]
        lines += ["", f"- Realised pnl on {len(closed)} closed lot(s): {_num(sum(pnl))}. Bps are "
                      "signed in the lot's favour; excess is over the benchmark for the same sessions."]
    return lines + ["", f"Open lots after the close: {len(close['open_lots'])}."]


def _skips_section(decision: Packet | None, close: Packet) -> list[str]:
    if decision is None:
        return ["Unknown: no decision packet."]
    skips: dict[str, list[Mapping[str, Any]]] = {}
    for item in decision["decisions"]:
        if item["action"] == "skip":
            skips.setdefault(str(item.get("reason") or "unspecified"), []).append(item)
    lines: list[str] = []
    for reason in sorted(skips):
        lines += [f"### {_cell(reason)} ({len(skips[reason])})", ""]
        lines += [f"- {_cell(d['symbol'])} ({_cell(d['sleeve'])}, {_cell(d.get('side'))}): "
                  f"{_cell(d.get('detail') or 'no explanation recorded', 400)}" for d in skips[reason]]
        lines.append("")
    return lines or ["None."]


def _reconciliation_section(decision: Packet | None, close: Packet) -> list[str]:
    if _reconciled(close):
        return ["OK: the journal's lots match the broker's positions."]
    mismatches = _mismatches(close)
    return [f"MISMATCH: {len(mismatches)} symbol(s) differ between the journal and the broker.", "",
            *_table(["Symbol", "Journal qty", "Broker qty"],
                    [[m.get("symbol"), m.get("journal_qty"), m.get("broker_qty")] for m in mismatches])]


def _schedule_section(decision: Packet | None, close: Packet) -> list[str]:
    schedule = close["schedule"]
    missed = schedule.get("missed_sessions") or []
    return [f"Close runs completed: {schedule.get('close_runs_completed')} of "
            f"{schedule.get('sessions_expected')} expected sessions. Missed: "
            + (", ".join(_cell(day) for day in missed) if missed else "none") + "."]


def _warnings_section(decision: Packet | None, close: Packet) -> list[str]:
    return [f"- [{_cell(e.get('level'))}] {_cell(e.get('ts'))} {_cell(e.get('kind'))}: "
            f"{_cell(e.get('message'), 400)}" for e in _flagged(close)] or ["None."]


_SECTIONS: tuple[tuple[str, Callable[[Packet | None, Packet], list[str]]], ...] = (
    ("Needs attention", _attention_section), ("Account and exposure", _account_section),
    ("Orders and fills", _orders_section), ("Lots opened", _opened_section),
    ("Lots closed", _closed_section), ("Skipped trades", _skips_section),
    ("Reconciliation", _reconciliation_section), ("Schedule", _schedule_section),
    ("Warnings", _warnings_section))


def deterministic_digest(decision_packet: Packet | None, close_packet: Packet) -> str:
    """The digest built from the packets alone, with no model involved.  Each
    section is built on its own, so a field of an unexpected shape costs that
    section and never the whole report."""
    close = close_packet
    lines = [f"# Daily digest: {close['session_date']}", "",
             f"Risk mode: {_cell(close['risk_mode'])}. Close packet {_cell(close['run_id'])} "
             f"generated at {_cell(close['generated_at'])}."]
    for heading, build in _SECTIONS:
        lines += ["", f"## {heading}", ""]
        try:
            lines += build(decision_packet, close)
        except Exception as exc:   # noqa: BLE001 - observability fails open
            log.exception("digest: section %r could not be built", heading)
            lines.append(f"Section unavailable: {type(exc).__name__} while reading the packets. "
                         "Check the outbox files by hand.")
    return "\n".join(lines) + "\n"


def build_digest(decision_packet: Mapping[str, Any] | None, close_packet: Mapping[str, Any], *,
                 gateway: LLMGateway | None) -> str:
    """The daily digest in Markdown: the deterministic report, then analyst
    notes written by the model from that same report when a gateway is given."""
    report = deterministic_digest(decision_packet, close_packet)
    session = close_packet["session_date"]
    notes = _model_section(
        gateway, "Analyst notes", job="digest", template=DIGEST_NOTES,
        payload={"session_date": session, "report": report}, links={"session_date": session})
    return report + notes + _audit_footer(gateway)


def _audit_footer(gateway: LLMGateway | None) -> str:
    """The audit log's head, quoted in the digest the operator receives so a
    later truncation of the log can be noticed from outside the database."""
    if gateway is None:
        return ""
    try:
        seq, row_hash = gateway.audit.head()
    except Exception:   # noqa: BLE001 - observability fails open
        log.exception("digest: the audit head could not be read")
        return ""
    return f"\n_LLM audit log head: row {seq}, hash {row_hash[:16]}._\n"


# ---- post-trade review ----

def _entry_plan(lot: Mapping[str, Any], packet: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The entry decision recorded for a lot (matched by lot id, else by
    sleeve and symbol) on its entry date, or None when it is not on file."""
    if packet is None:
        return None
    base_id = re.sub(r"\.p\d+$", "", str(lot.get("lot_id")))
    entries = [d for d in packet["decisions"] if d["action"] in ("enter_long", "enter_short")]
    match = next((d for d in entries if d.get("lot_id") == base_id), None) or next(
        (d for d in entries if (d["sleeve"], d["symbol"]) == (lot.get("sleeve"), lot.get("symbol"))),
        None)
    if match is None:
        return None
    return {key: match.get(key) for key in ("decision_id", "action", "qty", "ref_price", "reason",
                                            "detail", "strength", "signal")}


def review_trades(close_packet: Mapping[str, Any],
                  decision_packets_by_date: Mapping[str, Mapping[str, Any]], *,
                  gateway: LLMGateway | None) -> str:
    """Post-trade review of today's closed lots: plan at entry, outcome, and a
    model-written assessment that keeps process and outcome apart.  Returns an
    empty string when no lot was closed."""
    closed = close_packet["closed_lots"]
    if not closed:
        return ""
    session = close_packet["session_date"]
    lines = [f"# Post-trade review: {session}", ""]
    facts: list[dict[str, Any]] = []
    for lot in closed:
        plan = _entry_plan(lot, decision_packets_by_date.get(str(lot.get("entry_date"))))
        outcome = {key: lot.get(key) for key in ("entry_date", "exit_date", "entry_price", "exit_price",
                                                 "holding_days", "exit_reason", "pnl", "pnl_bps",
                                                 "benchmark_bps", "excess_bps")}
        facts.append({"lot_id": lot.get("lot_id"), "sleeve": lot.get("sleeve"),
                      "symbol": lot.get("symbol"), "side": lot.get("side"), "qty": lot.get("qty"),
                      "plan_at_entry": plan or "unknown: the entry decision is not on file",
                      "outcome": outcome})
        lines += [f"## {_cell(lot.get('lot_id'))}", "",
                  f"- {_cell(lot.get('side'))} {lot.get('qty')} {_cell(lot.get('symbol'))} in sleeve "
                  f"{_cell(lot.get('sleeve'))}, entered {_cell(lot.get('entry_date'))} at "
                  f"{_num(lot.get('entry_price'))}."]
        if plan is None:
            lines.append("- Plan at entry: unknown (the entry decision is not on file).")
        else:
            lines.append(f"- Plan at entry: reason {_cell(plan['reason'])}, signal "
                         f"{_cell(plan['signal'])}. {_cell(plan['detail'], 400)}")
        lines += [f"- Outcome: exited {_cell(lot.get('exit_date'))} at {_num(lot.get('exit_price'))} "
                  f"after {lot.get('holding_days')} holding day(s), exit reason "
                  f"{_cell(lot.get('exit_reason'))}; pnl {_num(lot.get('pnl'))} "
                  f"({_bps(lot.get('pnl_bps'))} bps, excess over benchmark "
                  f"{_bps(lot.get('excess_bps'))} bps).", ""]
    if len(facts) > MAX_REVIEW_LOTS:
        lines += [f"Only the first {MAX_REVIEW_LOTS} lots were sent to the model.", ""]
    facts = facts[:MAX_REVIEW_LOTS]
    return "\n".join(lines) + _model_section(
        gateway, "Assessment", job="review", template=TRADE_REVIEW,
        payload={"session_date": session, "lots": facts},
        links={"session_date": session, "lot_ids": [item["lot_id"] for item in facts]})


# ---- log triage ----

def _triage_validator(count: int) -> Callable[[Any], list[dict[str, Any]]]:
    """Strict validator: exactly one well-formed item for each of the events
    the template numbered 1 to ``count``."""
    indices = list(range(1, count + 1))

    def validate(data: Any) -> list[dict[str, Any]]:
        items = require_object(data, ("items",))["items"]
        if not isinstance(items, list):
            raise ValueError("items must be a list")
        clean = []
        for item in items:
            item = require_object(item, ("index", "category", "likely_cause", "operator_action"))
            clean.append({
                "index": require_int(item["index"], "index", 1, count),
                "category": require_choice(item["category"], "category", TRIAGE_CATEGORIES),
                "likely_cause": require_text(item["likely_cause"], "likely_cause", 200),
                "operator_action": require_text(item["operator_action"], "operator_action", 200)})
        if sorted(item["index"] for item in clean) != indices:
            raise ValueError("there must be exactly one item per listed event")
        return sorted(clean, key=lambda item: item["index"])
    return validate


def triage_events(close_packet: Mapping[str, Any], *, gateway: LLMGateway | None) -> str:
    """Triage of the session's warning and critical events: a plain listing,
    then the model's category, likely cause and operator action per event."""
    session = close_packet["session_date"]
    flagged = _flagged(close_packet)
    lines = [f"# Log triage: {session}", ""]
    if not flagged:
        return "\n".join(lines + ["No warning or critical events.", ""])
    lines += [f"{number}. [{_cell(e.get('level'))}] {_cell(e.get('ts'))} {_cell(e.get('kind'))}: "
              f"{_cell(e.get('message'), 500)}" for number, e in enumerate(flagged, start=1)]
    if len(flagged) > MAX_TRIAGE_EVENTS:
        lines += ["", f"Only the first {MAX_TRIAGE_EVENTS} events were sent to the model."]
    events = flagged[:MAX_TRIAGE_EVENTS]       # the template numbers them 1, 2, 3, ...

    def render(items: list[dict[str, Any]]) -> str:
        return "\n".join(_table(["Event", "Category", "Likely cause", "Operator action"],
                                [[item["index"], item["category"], item["likely_cause"],
                                  item["operator_action"]] for item in items]))

    return "\n".join(lines) + "\n" + _model_section(
        gateway, "Triage", job="triage", template=LOG_TRIAGE,
        payload={"session_date": session, "events": events}, links={"session_date": session},
        render=render, json_schema=TRIAGE_SCHEMA,
        validate=_triage_validator(len(events)))
