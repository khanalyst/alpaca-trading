"""Tier 2: the observe-only event-risk check and its later study.

For every entry decision the model is asked whether the supplied news shows an
event risk.  The verdict is recorded as "would veto" and nothing else happens:
there is no code path from a verdict to an order.  After a few months
``event_risk_study`` compares vetoed and non-vetoed trades; even a clear
result only justifies a human review, because blocking is not implemented.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, fields
from datetime import date
from pathlib import Path
from typing import Any, Collection, Mapping, Sequence

from .audit import utc_iso
from .gateway import (LLMGateway, require_bool, require_choice, require_number, require_object,
                      require_text)
from .packets import PacketError, load_packet
from .prompts import EVENT_RISK

log = logging.getLogger(__name__)

MAX_EVENT_RISK_CALLS = 40          # per session, highest notional first
MAX_NEWS_ITEMS = 10
CATEGORIES = ("earnings", "macro_release", "company_news", "regulatory_legal", "m_and_a",
              "none", "unknown")
# Sent to the provider; ranges and lengths are enforced by ``validate_verdict``
# because provider-side schemas do not support numeric or length keywords.
EVENT_RISK_SCHEMA = {
    "type": "object",
    "properties": {"would_veto": {"type": "boolean"},
                   "category": {"type": "string", "enum": list(CATEGORIES)},
                   "confidence": {"type": "number"},
                   "rationale": {"type": "string"}},
    "required": ["would_veto", "category", "confidence", "rationale"],
    "additionalProperties": False,
}
_KEYS = ("would_veto", "category", "confidence", "rationale")
FINAL_STATUSES = ("ok", "no_data")  # a verdict in one of these states is never replaced


def validate_verdict(data: Any) -> dict[str, Any]:
    """Strict check of a model verdict.  Nothing is coerced: the string
    "true" is not a boolean and an unknown category is not "unknown"."""
    data = require_object(data, _KEYS)
    return {"would_veto": require_bool(data["would_veto"], "would_veto"),
            "category": require_choice(data["category"], "category", CATEGORIES),
            "confidence": require_number(data["confidence"], "confidence", 0.0, 1.0),
            "rationale": require_text(data["rationale"], "rationale", 400)}


@dataclass(frozen=True)
class Verdict:
    """One observe-only verdict.  ``status`` is "ok" (model verdict),
    "no_data" (no news, no call), "invalid" (reply failed validation),
    "error" (call failed or was refused) or "not_evaluated" (over the call
    cap).  ``would_veto`` is None unless the status is ok or no_data, so a
    failure is never read as a veto or as a pass."""

    decision_id: str
    session_date: str
    symbol: str
    sleeve: str
    side: str
    client_order_id: str | None
    lot_id: str
    status: str
    would_veto: bool | None
    category: str | None
    confidence: float | None
    rationale: str
    audit_seq: int | None
    created_at: str


def _notional(decision: Mapping[str, Any]) -> float:
    try:
        return abs(float(decision.get("qty") or 0) * float(decision.get("ref_price") or 0))
    except (TypeError, ValueError, OverflowError):
        return 0.0


def event_risk(decision_packet: Mapping[str, Any], *, gateway: LLMGateway,
               settled: Collection[str] = ()) -> list[Verdict]:
    """One verdict per ENTER decision, largest notional first.  Decisions
    without news get a "no_data" verdict without a model call.  Decisions
    whose id is in ``settled`` already hold a final verdict: they are left
    out, so a re-run spends its calls only on the ones still open."""
    session = decision_packet["session_date"]
    news = decision_packet.get("news") or {}
    entries = [d for d in decision_packet["decisions"]
               if d["action"] in ("enter_long", "enter_short") and d["decision_id"] not in settled]
    entries.sort(key=lambda d: (-_notional(d), d["decision_id"]))
    verdicts: list[Verdict] = []
    calls = 0
    halted = False                      # set when a call could not be audited: stop spending
    for decision in entries:
        symbol, sleeve = decision["symbol"], decision["sleeve"]
        lot_id = decision.get("lot_id") or f"{session.replace('-', '')}-{sleeve}-{symbol}"
        links = {"session_date": session, "decision_id": decision["decision_id"],
                 "client_order_id": decision.get("client_order_id"), "lot_id": lot_id}
        items = [item for item in news.get(symbol) or [] if isinstance(item, dict)][:MAX_NEWS_ITEMS]
        answer: dict[str, Any] = {"would_veto": None, "category": None, "confidence": None}
        seq = None
        if not items:
            status, rationale = "no_data", "no news supplied"
            answer.update(would_veto=False, category="unknown")
        elif halted:
            status, rationale = "error", "not attempted: an earlier call could not be completed"
        elif calls >= MAX_EVENT_RISK_CALLS:
            status, rationale = "not_evaluated", "over the per-session call cap"
        else:
            calls += 1
            facts = {key: decision.get(key) for key in (
                "symbol", "sleeve", "group", "sector", "action", "side", "qty", "ref_price",
                "reason", "detail", "strength", "signal")}
            try:
                outcome = gateway.call(
                    job="event_risk", template=EVENT_RISK, links=links,
                    payload={"session_date": session, "generated_at": decision_packet["generated_at"],
                             "decision": facts, "news": items},
                    json_schema=EVENT_RISK_SCHEMA, validate=validate_verdict)
            except Exception as exc:   # noqa: BLE001 - keep the verdicts already paid for
                log.exception("event risk: the call for %s could not be completed",
                              decision["decision_id"])
                halted = True
                status, rationale = "error", f"the call could not be completed ({type(exc).__name__})"
            else:
                seq = outcome.seq
                if outcome.ok:
                    status, rationale = "ok", outcome.data["rationale"]
                    answer = {key: outcome.data[key] for key in answer}
                elif outcome.status == "invalid_output":
                    status, rationale = "invalid", "the reply failed validation"
                else:
                    status, rationale = "error", f"the call did not complete ({outcome.status})"
        verdicts.append(Verdict(
            decision_id=decision["decision_id"], session_date=session, symbol=symbol, sleeve=sleeve,
            side=str(decision.get("side") or ""), client_order_id=decision.get("client_order_id"),
            lot_id=lot_id, status=status, rationale=rationale, audit_seq=seq,
            created_at=utc_iso(gateway.now()), **answer))
    return verdicts


# ---- storage (analyst.sqlite3, table event_risk) ----

_COLUMNS = tuple(item.name for item in fields(Verdict))


def _connect(db_path: Path | str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE IF NOT EXISTS event_risk (decision_id TEXT PRIMARY KEY, "
        "session_date TEXT NOT NULL, symbol TEXT NOT NULL, sleeve TEXT NOT NULL, side TEXT NOT NULL, "
        "client_order_id TEXT, lot_id TEXT NOT NULL, status TEXT NOT NULL, would_veto INTEGER, "
        "category TEXT, confidence REAL, rationale TEXT NOT NULL, audit_seq INTEGER, "
        "created_at TEXT NOT NULL)")
    return db


def store_verdicts(db_path: Path | str, verdicts: Sequence[Verdict]) -> None:
    """Save verdicts.  The first valid verdict for a decision wins: a later
    run may replace a failed attempt but never an "ok" or "no_data" verdict,
    so a verdict cannot be re-rolled once the trade's outcome is known."""
    updates = ", ".join(f"{name} = excluded.{name}" for name in _COLUMNS[1:])
    sql = (f"INSERT INTO event_risk ({', '.join(_COLUMNS)}) "
           f"VALUES ({', '.join('?' for _ in _COLUMNS)}) "
           f"ON CONFLICT(decision_id) DO UPDATE SET {updates} "
           f"WHERE event_risk.status NOT IN {FINAL_STATUSES!r}")
    with closing(_connect(db_path)) as db, db:
        db.executemany(sql, [tuple(asdict(verdict).values()) for verdict in verdicts])


def load_verdicts(db_path: Path | str, session_date: str | None = None) -> list[Verdict]:
    """Stored verdicts, optionally for one session, in decision order.
    Reading never creates the database."""
    if not Path(db_path).exists():
        return []
    where, params = ("WHERE session_date = ?", (session_date,)) if session_date else ("", ())
    with closing(_connect(db_path)) as db:
        rows = db.execute(f"SELECT * FROM event_risk {where} ORDER BY session_date, decision_id",
                          params).fetchall()
    return [Verdict(**{**dict(row), "would_veto": None if row["would_veto"] is None
                       else bool(row["would_veto"])}) for row in rows]


# ---- the study ----

def _closed_lots(outbox_dir: Path) -> dict[str, list[dict[str, Any]]]:
    """Closed pieces from every readable close packet, grouped by lot.  A
    partial close has id ``<lot_id>.pN`` and belongs to ``<lot_id>``."""
    pieces: dict[str, dict[str, Any]] = {}
    for path in sorted(Path(outbox_dir).glob("*/close.json")):
        try:
            packet = load_packet(path, "close")
        except PacketError:
            continue
        for lot in packet["closed_lots"]:
            pieces[lot["lot_id"]] = lot
    lots: dict[str, list[dict[str, Any]]] = {}
    for piece_id, lot in pieces.items():
        lots.setdefault(re.sub(r"\.p\d+$", "", piece_id), []).append(lot)
    return lots


def _lot_outcome(pieces: Sequence[Mapping[str, Any]]) -> tuple[float, str, bool] | None:
    """Quantity-weighted bps of a lot, its entry ISO week, and whether any
    piece fell back from ``excess_bps`` to ``pnl_bps``."""
    total, weight, fallback = 0.0, 0.0, False
    for piece in pieces:
        value = piece.get("excess_bps")
        if value is None:
            value, fallback = piece.get("pnl_bps"), True
        qty = abs(piece.get("qty") or 0)
        if not isinstance(value, (int, float)) or not qty:
            return None
        total, weight = total + value * qty, weight + qty
    try:
        year, week, _ = date.fromisoformat(str(pieces[0].get("entry_date"))).isocalendar()
    except ValueError:
        return None
    return total / weight, f"{year}-W{week:02d}", fallback


def event_risk_study(analyst_db: Path | str, outbox_dir: Path | str) -> dict[str, Any]:
    """Compare closed trades the model would have vetoed with those it would
    not.  Only model verdicts ("ok") are joined: a trade without news never
    reached the model, so it is counted on its own line and kept out of the
    comparison and the veto rate.  The difference is vetoed minus non-vetoed
    mean bps (``excess_bps``, falling back to ``pnl_bps``); its t statistic is
    cluster-robust by ISO week of entry, computed from the influence values of
    the difference."""
    from ..stats import cluster_t        # only the study needs the statistics module

    verdicts = load_verdicts(analyst_db)
    lots = _closed_lots(Path(outbox_dir))
    by_status: dict[str, int] = {}
    groups: dict[bool, list[tuple[float, str]]] = {True: [], False: []}
    fallbacks = no_news = 0
    for verdict in verdicts:
        by_status[verdict.status] = by_status.get(verdict.status, 0) + 1
        outcome = _lot_outcome(lots[verdict.lot_id]) if verdict.lot_id in lots else None
        if outcome is None or verdict.status != "ok" or verdict.would_veto is None:
            no_news += outcome is not None and verdict.status == "no_data"
            continue
        groups[verdict.would_veto].append(outcome[:2])
        fallbacks += outcome[2]
    vetoed, passed = groups[True], groups[False]
    total = len(vetoed) + len(passed)
    mean_vetoed = sum(v for v, _ in vetoed) / len(vetoed) if vetoed else None
    mean_passed = sum(v for v, _ in passed) / len(passed) if passed else None
    difference = t_stat = None
    clusters = 0
    if vetoed and passed:
        difference = mean_vetoed - mean_passed
        pseudo = ([difference + (v - mean_vetoed) * total / len(vetoed) for v, _ in vetoed]
                  + [difference - (v - mean_passed) * total / len(passed) for v, _ in passed])
        _, t_value, clusters = cluster_t(pseudo, [week for _, week in vetoed + passed])
        t_stat = float(t_value) if t_value == t_value else None        # NaN: no variation
    veto_rate = len(vetoed) / total if total else None
    eligible = bool(len(vetoed) >= 30 and veto_rate <= 0.25 and t_stat is not None and t_stat <= -2)
    result = {
        "verdicts": len(verdicts), "verdicts_by_status": by_status, "closed_trades_joined": total,
        "closed_trades_without_news": no_news,
        "vetoed": len(vetoed), "not_vetoed": len(passed), "veto_rate": veto_rate,
        "mean_bps_vetoed": mean_vetoed, "mean_bps_not_vetoed": mean_passed,
        "difference_bps": difference, "t_stat": t_stat, "weeks": clusters,
        "trades_using_pnl_bps_fallback": fallbacks, "eligible_for_blocking_review": eligible,
    }
    result["report"] = _study_report(result)
    return result


def _study_report(r: Mapping[str, Any]) -> str:
    def show(value: Any, pattern: str) -> str:
        return "n/a" if value is None else pattern.format(value)

    return "\n".join([
        "Event-risk observe-only study",
        f"Verdicts recorded: {r['verdicts']} {dict(sorted(r['verdicts_by_status'].items()))}.",
        f"Closed trades with a model verdict: {r['closed_trades_joined']} "
        f"({r['vetoed']} would-veto, {r['not_vetoed']} not; veto rate {show(r['veto_rate'], '{:.1%}')}). "
        f"Closed trades without news, which the model never saw and the study leaves out: "
        f"{r['closed_trades_without_news']}.",
        f"Mean result: would-veto {show(r['mean_bps_vetoed'], '{:+.1f} bps')}, "
        f"not vetoed {show(r['mean_bps_not_vetoed'], '{:+.1f} bps')}; difference "
        f"{show(r['difference_bps'], '{:+.1f} bps')}, t {show(r['t_stat'], '{:+.2f}')} "
        f"clustered over {r['weeks']} entry weeks. Results are excess over the benchmark; "
        f"{r['trades_using_pnl_bps_fallback']} trade(s) fell back to raw pnl.",
        "Gate (at least 30 would-veto trades, veto rate at most 25%, t at most -2): "
        + ("PASSED." if r["eligible_for_blocking_review"] else "not passed."),
        "Blocking is not implemented: verdicts never reach the trader. Passing the gate only "
        "justifies a human review of whether to build it; it does not switch anything on.",
    ])
