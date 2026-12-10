"""The risk state machine of the runner.

One mode is stored in the journal (``Store`` state key ``risk``), so a restart
never changes it.  Two modes are set automatically from the account's equity:
``DAILY_LOSS_STOP`` (no entries for the rest of that session; it lapses by
itself the next session) and ``DRAWDOWN_PAUSE`` (no entries until the operator
acknowledges the drawdown).  ``PAUSED`` and ``KILLED`` belong to the operator
and are never cleared automatically.  Exits continue in every mode except
``KILLED``, where no order of any kind is sent.

Every change of mode is journalled as an event and returned as a
``Transition`` so the caller can alert.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Mapping, Sequence

from .config import RiskConfig
from .models import AccountSnapshot, Group, Instrument, Lot, RiskMode, Side
from .store import Store

STATE_KEY = "risk"
_TOLERANCE = 1e-12             # absorbs float noise when a move sits exactly on a threshold


class RiskError(RuntimeError):
    """An operator action that the current mode does not allow."""


@dataclass(frozen=True)
class Transition:
    previous: RiskMode
    mode: RiskMode
    reason: str
    level: str                  # alert level: "info", "warning" or "critical"


def _load(store: Store) -> dict:
    state = store.get_state(STATE_KEY) or {}
    return {"mode": state.get("mode", RiskMode.RUNNING.value), "session": state.get("session"),
            "reason": state.get("reason", ""), "peak_reset": state.get("peak_reset")}


def _lapsed(state: Mapping, session_date: date) -> bool:
    """A daily loss stop only holds for the session it was set in."""
    return (state["mode"] == RiskMode.DAILY_LOSS_STOP.value
            and state["session"] != session_date.isoformat())


def current_mode(store: Store, session_date: date) -> RiskMode:
    """The mode in force for ``session_date``.  Reads only."""
    state = _load(store)
    return RiskMode.RUNNING if _lapsed(state, session_date) else RiskMode(state["mode"])


def stored_reason(store: Store) -> str:
    """The reason recorded with the stored mode, for status displays."""
    return _load(store)["reason"]


def _switch(store: Store, state: dict, mode: RiskMode, reason: str, level: str, *,
            session: date | None = None, peak_reset: dict | None = None) -> Transition:
    """Store the new mode and journal the change in one transaction."""
    previous = RiskMode(state["mode"])
    state.update(mode=mode.value, reason=reason,
                 session=session.isoformat() if session else None)
    if peak_reset is not None:
        state["peak_reset"] = peak_reset
    with store.transaction():
        store.set_state(STATE_KEY, state)
        store.log_event(level, "risk_mode",
                        f"Risk mode {previous.value} -> {mode.value}: {reason}",
                        {"from": previous.value, "to": mode.value})
    return Transition(previous, mode, reason, level)


def _reference_peak(store: Store, state: Mapping, equity: float) -> float:
    """Highest closing equity since the last acknowledged drawdown, or the
    current equity when that is higher."""
    reset = state.get("peak_reset") or {}
    since = date.fromisoformat(reset["since"]) if reset.get("since") else None
    return max(equity, store.peak_equity(since) or 0.0, float(reset.get("equity") or 0.0))


def evaluate(store: Store, account: AccountSnapshot, session_date: date,
             risk_config: RiskConfig) -> list[Transition]:
    """Apply the automatic rules to the current account and return the changes.

    A drawdown of ``drawdown_pause_pct`` from the reference peak sets
    ``DRAWDOWN_PAUSE``; otherwise a loss of ``daily_loss_stop_pct`` against the
    previous close sets ``DAILY_LOSS_STOP`` for this session.  Operator modes
    and an existing drawdown pause are left alone.
    """
    state = _load(store)
    changes: list[Transition] = []
    if _lapsed(state, session_date):
        changes.append(_switch(store, state, RiskMode.RUNNING,
                               f"the daily loss stop of {state['session']} has lapsed", "info"))
    mode = RiskMode(state["mode"])
    if mode in (RiskMode.KILLED, RiskMode.PAUSED, RiskMode.DRAWDOWN_PAUSE):
        return changes
    equity = account.equity
    peak = _reference_peak(store, state, equity)
    if peak > 0 and equity / peak - 1.0 <= -risk_config.drawdown_pause_pct:
        changes.append(_switch(
            store, state, RiskMode.DRAWDOWN_PAUSE,
            f"equity {equity:,.0f} is {(1 - equity / peak) * 100:.1f}% below its peak of "
            f"{peak:,.0f} (limit {risk_config.drawdown_pause_pct * 100:.1f}%)", "critical"))
    elif (mode is RiskMode.RUNNING and account.last_equity > 0
          and equity / account.last_equity - 1.0 <= -risk_config.daily_loss_stop_pct):
        changes.append(_switch(
            store, state, RiskMode.DAILY_LOSS_STOP,
            f"equity {equity:,.0f} is {(1 - equity / account.last_equity) * 100:.1f}% below "
            f"the previous close (limit {risk_config.daily_loss_stop_pct * 100:.1f}%)",
            "warning", session=session_date))
    return changes


# --------------------------------------------------------------------------
# Operator actions
# --------------------------------------------------------------------------

def pause(store: Store, reason: str) -> Transition:
    """Stop new entries until ``resume``.  Exits continue."""
    state = _load(store)
    if state["mode"] == RiskMode.KILLED.value:
        raise RiskError("the runner is killed; use unkill first")
    return _switch(store, state, RiskMode.PAUSED, reason or "operator pause", "warning")


def resume(store: Store, *, today: date, ack_drawdown: bool = False,
           equity: float | None = None) -> Transition | None:
    """Allow entries again.  Leaving ``DRAWDOWN_PAUSE`` needs the explicit
    acknowledgement, which also restarts the drawdown measurement from
    ``equity`` (the current account equity).  Returns None when the runner
    was already running."""
    state = _load(store)
    mode = RiskMode(state["mode"])
    if mode is RiskMode.KILLED:
        raise RiskError("the runner is killed; use unkill first")
    if mode is RiskMode.DRAWDOWN_PAUSE and not ack_drawdown:
        raise RiskError("the runner is in a drawdown pause; resume with --ack-drawdown "
                        "to acknowledge the loss and restart the drawdown measurement")
    if mode is RiskMode.DAILY_LOSS_STOP and not _lapsed(state, today):
        raise RiskError("the daily loss stop holds until the end of the session")
    peak_reset = None
    if ack_drawdown:
        if equity is None or not equity > 0:
            raise RiskError("acknowledging a drawdown needs the current account equity")
        peak_reset = {"since": today.isoformat(), "equity": float(equity)}
    if mode is RiskMode.RUNNING and peak_reset is None:
        return None
    reason = "operator resume" + (
        f"; drawdown acknowledged, peak reset to {equity:,.0f}" if peak_reset else "")
    return _switch(store, state, RiskMode.RUNNING, reason, "info", peak_reset=peak_reset)


def kill(store: Store, reason: str) -> Transition:
    """Stop every order, exits included, until ``unkill``."""
    return _switch(store, _load(store), RiskMode.KILLED, reason or "operator kill", "critical")


def unkill(store: Store) -> Transition:
    """Leave ``KILLED`` for ``PAUSED``: exits flow again, entries wait for an
    explicit ``resume``."""
    state = _load(store)
    if state["mode"] != RiskMode.KILLED.value:
        raise RiskError("the runner is not killed")
    return _switch(store, state, RiskMode.PAUSED,
                   "operator unkill; entries stay paused until resume", "warning")


# --------------------------------------------------------------------------
# What a mode allows
# --------------------------------------------------------------------------

def entries_allowed(mode: RiskMode) -> tuple[bool, str]:
    """(allowed, reason code).  Only ``RUNNING`` opens new positions."""
    return (True, "") if mode is RiskMode.RUNNING else (False, mode.value)


def orders_allowed(mode: RiskMode) -> bool:
    """False only for ``KILLED``; every other mode still sends exits."""
    return mode is not RiskMode.KILLED


def _catastrophe_threshold(instrument: Instrument, side: Side,
                           risk_config: RiskConfig) -> float | None:
    limits = risk_config.catastrophe_exit
    if instrument.group is Group.INDEX_ETF:
        return limits.index_etf
    if instrument.group is Group.SECTOR_ETF:
        return limits.sector_etf
    return limits.stock_long if side is Side.LONG else limits.stock_short


def catastrophe_exits(lots: Sequence[Lot], prices: Mapping[str, float],
                      instruments: Mapping[str, Instrument],
                      risk_config: RiskConfig) -> list[tuple[Lot, float]]:
    """Open lots whose adverse move from entry has reached their group's
    threshold, with that move as a positive fraction.  A lot without a usable
    price, without an instrument, or in a group whose threshold is None is
    never returned."""
    out: list[tuple[Lot, float]] = []
    for lot in lots:
        price, instrument = prices.get(lot.symbol), instruments.get(lot.symbol)
        if not lot.is_open or instrument is None or price is None or not price > 0:
            continue
        threshold = _catastrophe_threshold(instrument, lot.side, risk_config)
        adverse = -lot.side.sign * (price / lot.entry_price - 1.0)
        if threshold is not None and adverse >= threshold - _TOLERANCE:
            out.append((lot, adverse))
    return out
