"""Shared fakes and packet fixtures for the analyst tests (no tests here).

The packets follow section 8 of the build contract field for field.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from book.analyst.providers import ProviderResult, ProviderTimeout
from book.config import LLMConfig

SESSION = "2026-12-10"
NOW = datetime(2026, 12, 10, 21, 0, tzinfo=timezone.utc)      # 16:00 New York
LLM = LLMConfig(enabled=True)


class FakeClock:
    """A clock that moves forward one second per reading."""

    def __init__(self, start: datetime = NOW) -> None:
        self.now = start

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


class FakeProvider:
    """Scripted provider.  Each script item answers one call: a string is the
    reply text, a dict or list is sent as JSON, an exception is raised, and a
    ``ProviderResult`` is returned as is.  With the script used up it repeats
    ``default``."""

    name = "fake"

    def __init__(self, script: list[Any] | None = None, default: Any = "Notes.") -> None:
        self.script = list(script or [])
        self.default = default
        self.calls: list[dict[str, Any]] = []

    def complete(self, **kwargs: Any) -> ProviderResult:
        self.calls.append(kwargs)
        item = self.script.pop(0) if self.script else self.default
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, ProviderResult):
            return item
        text = item if isinstance(item, str) else json.dumps(item)
        return ProviderResult(text=text, model=kwargs["model"], input_tokens=len(kwargs["user"]) // 4,
                              output_tokens=max(1, len(text) // 4), raw={"id": "fake", "text": text})


def timeout() -> ProviderTimeout:
    return ProviderTimeout("fake timeout after 60s")


VETO = {"would_veto": True, "category": "earnings", "confidence": 0.8,
        "rationale": "Earnings are due before the likely exit [1]."}
PASS = {"would_veto": False, "category": "none", "confidence": 0.7,
        "rationale": "The items show no event risk."}


def _decision(sleeve: str, symbol: str, action: str, side: str, qty: int, price: float,
              reason: str, detail: str, *, group: str = "stock", sector: str = "",
              order: str | None = None, lot: bool = False, signal: dict | None = None) -> dict:
    ymd = SESSION.replace("-", "")
    return {"decision_id": f"{SESSION}/{sleeve}/{symbol}/{action}", "sleeve": sleeve,
            "symbol": symbol, "group": group, "sector": sector, "action": action, "side": side,
            "qty": qty, "ref_price": price, "reason": reason, "detail": detail,
            "strength": 4.2 if action.startswith("enter") else 0.0, "signal": signal or {},
            "lot_id": f"{ymd}-{sleeve}-{symbol}" if lot else None, "client_order_id": order,
            "bid": price - 0.01, "ask": price + 0.01, "spread_bps": 0.4}


def decision_packet() -> dict:
    """A decision packet with two entries with news, one entry without news,
    one exit and two skips."""
    return copy.deepcopy({
        "schema": 1, "kind": "decision", "session_date": SESSION,
        "generated_at": "2026-12-10T20:45:10+00:00", "run_id": "close-20261210",
        "config_fingerprint": "abc123", "code_version": "deadbeef", "risk_mode": "running",
        "account": {"equity": 100000.0, "cash": 60000.0, "last_equity": 99500.0},
        "exposure_before": {"long": 30000.0, "short": 8000.0},
        "exposure_after": {"long": 46000.0, "short": 14000.0},
        "sleeves": [{"name": "etf_dip_buy", "kind": "dip_buy", "side": "long", "status": "core",
                     "size_multiplier": 1.0},
                    {"name": "stock_fade", "kind": "rally_fade", "side": "short",
                     "status": "probationary", "size_multiplier": 0.5}],
        "decisions": [
            _decision("etf_dip_buy", "SPY", "enter_long", "long", 20, 600.0, "rsi_below",
                      "Entered: RSI(2) 6.1 is below 10 and the close is above the 200-day average.",
                      group="index_etf", order="bk-20261210-close-SPY-b", lot=True,
                      signal={"rsi": 6.1, "sma_200": 560.0}),
            _decision("stock_fade", "NVDA", "enter_short", "short", 30, 200.0, "rsi_above",
                      "Entered: RSI(2) 96 is above 90 and the close is below the 200-day average.",
                      sector="Technology", order="bk-20261210-close-NVDA-s", lot=True,
                      signal={"rsi": 96.0}),
            _decision("etf_dip_buy", "IWM", "enter_long", "long", 10, 220.0, "rsi_below",
                      "Entered: RSI(2) 8.0 is below 10.", group="index_etf",
                      order="bk-20261210-close-IWM-b", lot=True),
            _decision("etf_dip_buy", "QQQ", "exit", "long", 15, 520.0, "close_above_exit_sma",
                      "Exit: the close is above the 5-day average.", group="index_etf",
                      order="bk-20261210-close-QQQ-s"),
            _decision("etf_dip_buy", "XLF", "skip", "long", 0, 50.0, "cap_sector_etf",
                      "Skipped: adding XLF would take sector ETF exposure to 43% against a 40% cap.",
                      group="sector_etf", sector="Financials"),
            _decision("stock_fade", "TSLA", "skip", "short", 0, 400.0, "event_gap_filter",
                      "Skipped: TSLA moved 9% on 3 times normal volume yesterday.",
                      sector="Consumer Discretionary"),
        ],
        "orders": [
            {"client_order_id": "bk-20261210-close-SPY-b", "symbol": "SPY", "side": "buy", "qty": 20,
             "type": "market", "time_in_force": "cls", "limit_price": None, "ref_price": 600.0,
             "status": "accepted"},
            {"client_order_id": "bk-20261210-close-NVDA-s", "symbol": "NVDA", "side": "sell",
             "qty": 30, "type": "market", "time_in_force": "cls", "limit_price": None,
             "ref_price": 200.0, "status": "accepted"},
        ],
        "news": {
            "SPY": [{"headline": "Fed decision due next week", "summary": "Markets await the FOMC.",
                     "source": "newswire", "created_at": "2026-12-10T14:00:00+00:00",
                     "url": "https://example.com/a"}],
            "NVDA": [{"headline": "NVDA reports earnings tomorrow after the close",
                      "summary": "Analysts expect strong data-centre revenue.", "source": "newswire",
                      "created_at": "2026-12-10T12:00:00+00:00", "url": "https://example.com/b"},
                     {"headline": "Chip export rules under review", "summary": "",
                      "source": "newswire", "created_at": "2026-12-09T18:00:00+00:00", "url": ""}],
            "XLF": [],
        },
    })


def closed_lot(lot_id: str, sleeve: str, symbol: str, side: str, entry_date: str, pnl_bps: float,
               excess_bps: float | None, *, exit_date: str = SESSION, qty: int = 15) -> dict:
    return {"lot_id": lot_id, "sleeve": sleeve, "symbol": symbol, "side": side, "qty": qty,
            "entry_date": entry_date, "entry_price": 500.0, "exit_date": exit_date,
            "exit_price": 500.0 * (1 + pnl_bps / 10000), "exit_reason": "close_above_exit_sma",
            "holding_days": 3, "pnl": qty * 500.0 * pnl_bps / 10000, "pnl_bps": pnl_bps,
            "benchmark_bps": None if excess_bps is None else pnl_bps - excess_bps,
            "excess_bps": excess_bps}


def close_packet() -> dict:
    """A close packet with a fill, a rejected order, one closed lot, a
    reconciliation mismatch, a missed session and warning events."""
    return copy.deepcopy({
        "schema": 1, "kind": "close", "session_date": SESSION,
        "generated_at": "2026-12-10T21:20:00+00:00", "run_id": "reconcile-20261210",
        "risk_mode": "running",
        "account": {"equity": 100250.0, "cash": 52000.0, "last_equity": 99500.0},
        "exposure": {"long": 42000.0, "short": 8000.0},
        "orders": [
            {"client_order_id": "bk-20261210-close-SPY-b", "symbol": "SPY", "side": "buy", "qty": 20,
             "filled_qty": 20, "filled_avg_price": 600.3, "status": "filled", "ref_price": 600.0,
             "official_close": 600.3, "slippage_bps_vs_ref": 5.0, "slippage_bps_vs_close": 0.0,
             "reject_reason": ""},
            {"client_order_id": "bk-20261210-close-NVDA-s", "symbol": "NVDA", "side": "sell",
             "qty": 30, "filled_qty": 0, "filled_avg_price": None, "status": "rejected",
             "ref_price": 200.0, "official_close": 199.5, "slippage_bps_vs_ref": None,
             "slippage_bps_vs_close": None, "reject_reason": "no shares to borrow | try later"},
        ],
        "opened_lots": [{"lot_id": "20261210-etf_dip_buy-SPY", "sleeve": "etf_dip_buy",
                         "symbol": "SPY", "side": "long", "qty": 20, "entry_date": SESSION,
                         "entry_price": 600.3}],
        "closed_lots": [closed_lot("20261207-etf_dip_buy-QQQ", "etf_dip_buy", "QQQ", "long",
                                   "2026-12-07", 120.0, 45.0)],
        "open_lots": [{"lot_id": "20261210-etf_dip_buy-SPY", "sleeve": "etf_dip_buy", "symbol": "SPY",
                       "side": "long", "qty": 20, "entry_date": SESSION, "entry_price": 600.3,
                       "last_price": 600.3, "unrealised_bps": 0.0}],
        "events": [
            {"ts": "2026-12-10T20:45:00+00:00", "level": "info", "kind": "close_run",
             "message": "close run started"},
            {"ts": "2026-12-10T20:50:02+00:00", "level": "warning", "kind": "order_rejected",
             "message": "NVDA sell 30 rejected: no shares to borrow"},
            {"ts": "2026-12-10T21:19:00+00:00", "level": "critical", "kind": "reconciliation",
             "message": "journal and broker disagree on XLE"},
        ],
        "reconciliation": {"ok": False,
                           "mismatches": [{"symbol": "XLE", "journal_qty": 40, "broker_qty": 0}]},
        "schedule": {"sessions_expected": 21, "close_runs_completed": 20,
                     "missed_sessions": ["2026-11-27"]},
        "equity_tail": [{"session_date": "2026-12-09", "equity": 99500.0},
                        {"session_date": SESSION, "equity": 100250.0}],
    })


TRIAGE_OK = {"items": [
    {"index": 1, "category": "broker", "likely_cause": "No shares were available to borrow.",
     "operator_action": "none"},
    {"index": 2, "category": "reconciliation", "likely_cause": "unknown",
     "operator_action": "Compare the XLE position at the broker with the journal."}]}

SPEC = {"family": "post-earnings drift", "title": "Drift after guidance raises",
        "mechanism": "Investors under-react to raised guidance in mid caps.",
        "universe": "US mid caps", "signal_definition": "Long for 20 sessions after a raise.",
        "data_required": "Earnings releases with guidance text.",
        "test_design": "Event study against a size-matched benchmark, 10 bps costs.",
        "primary_metric": "mean 20-day excess return", "expected_sign": "positive",
        "min_sample": 200}
