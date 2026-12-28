"""Tier 3, second route: the model proposes research grids.

The model picks from the rule templates of ``book.research`` and stays inside
their parameter ranges; the reply is validated by the same code that reads a
grid file, so nothing outside the templates can come through.  The test
windows are set here, not by the model.  A proposal is a file in a folder: a
person reads it and decides whether to run it with ``python -m book research
sweep``, which is the only place a test is charged.  Nothing here runs a test.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any, Mapping, Sequence

from .. import research
from ..models import Group
from .gateway import (LLMGateway, require_choice, require_number, require_object,
                      require_text)
from .prompts import GRIDS

MAX_GRIDS = 5
# ETFs the model may add to the sector-ETF group, with the label they trade under.
EXTRA_ETFS = {"TLT": "Treasuries long", "IEF": "Treasuries medium", "LQD": "Corporate bonds",
              "HYG": "High-yield bonds", "GLD": "Gold", "SLV": "Silver", "DBC": "Commodities",
              "EFA": "Developed ex US", "EEM": "Emerging markets", "VNQ": "Real estate"}
GROUPS = tuple(group.value for group in Group)
_ITEM_KEYS = ("id", "title", "rationale", "kind", "groups", "extra_etfs", "size_multiplier",
              "parameters")
GRIDS_SCHEMA = {
    "type": "object",
    "properties": {"grids": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "string"}, "title": {"type": "string"},
            "rationale": {"type": "string"},
            "kind": {"type": "string", "enum": list(research.TEMPLATES)},
            "groups": {"type": "array", "items": {"type": "string", "enum": list(GROUPS)}},
            "extra_etfs": {"type": "array", "items": {"type": "string",
                                                      "enum": list(EXTRA_ETFS)}},
            "size_multiplier": {"type": "number"},
            "parameters": {"type": "array", "items": {
                "type": "object",
                "properties": {"name": {"type": "string"},
                               "values": {"type": "array", "items": {"type": "number"}}},
                "required": ["name", "values"], "additionalProperties": False}}},
        "required": list(_ITEM_KEYS), "additionalProperties": False}}},
    "required": ["grids"],
    "additionalProperties": False,
}


class GridProposalError(ValueError):
    """The proposal call failed or its reply cannot be used."""


def _grid(item: Any, today: date, taken: set[str]) -> dict[str, Any]:
    """One proposed item as a grid specification; ValueError when unusable."""
    item = require_object(item, _ITEM_KEYS)
    ident = require_text(item["id"], "id", 60)
    if ident in taken:
        raise ValueError(f"id {ident} is already used")
    kind = require_choice(item["kind"], "kind", tuple(research.TEMPLATES))
    if not isinstance(item["groups"], list) or not item["groups"]:
        raise ValueError("groups must be a non-empty list")
    groups = [require_choice(group, "groups", GROUPS) for group in item["groups"]]
    if not isinstance(item["extra_etfs"], list):
        raise ValueError("extra_etfs must be a list")
    extra = [require_choice(symbol, "extra_etfs", tuple(EXTRA_ETFS))
             for symbol in item["extra_etfs"]]
    if extra and Group.SECTOR_ETF.value not in groups:
        raise ValueError("extra_etfs trade in the sector_etf group, which is not in groups")
    if not isinstance(item["parameters"], list) or not item["parameters"]:
        raise ValueError("parameters must be a non-empty list")
    fixed: dict[str, float] = {}
    swept: dict[str, list[float]] = {}
    for entry in item["parameters"]:
        entry = require_object(entry, ("name", "values"))
        name = require_text(entry["name"], "parameter name", 40)
        if name in fixed or name in swept:
            raise ValueError(f"parameter {name} is listed twice")
        if not isinstance(entry["values"], list) or not entry["values"]:
            raise ValueError(f"parameter {name} needs at least one value")
        values = [require_number(value, f"parameter {name}", -1e9, 1e9)
                  for value in entry["values"]]
        if len(values) == 1:
            fixed[name] = values[0]
        else:
            swept[name] = values
    raw: dict[str, Any] = {
        "id": ident, "title": require_text(item["title"], "title", 200),
        "rationale": require_text(item["rationale"], "rationale", 2000),
        "origin": "model", "kind": kind, "groups": groups,
        "size_multiplier": require_number(item["size_multiplier"], "size_multiplier", 0.05, 1.0),
    }
    if extra:
        raw["universe"] = {"extra_etfs": {symbol: EXTRA_ETFS[symbol] for symbol in extra}}
    if fixed:
        raw["fixed"] = fixed
    if swept:
        raw["grid"] = swept
    raw.update(research.default_windows([Group(group) for group in groups], today))
    grid = research.grid_from_mapping(raw)        # the same check a grid file gets
    if len(grid.variants) < 2:
        raise ValueError(f"{ident}: a proposal must sweep at least one parameter")
    return raw


def validate_grids(data: Any, *, today: date, taken: Sequence[str] = ()) -> list[dict[str, Any]]:
    """Strict check of the model's reply: one to five usable, distinct grids."""
    items = require_object(data, ("grids",))["grids"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_GRIDS:
        raise ValueError(f"grids must be a list of 1 to {MAX_GRIDS} items")
    used = set(taken)
    out = []
    for item in items:
        raw = _grid(item, today, used)
        used.add(raw["id"])
        out.append(raw)
    return out


def earlier_tests(folder: Path | str) -> list[dict[str, Any]]:
    """What the model is told about earlier tests: the question and its verdict."""
    target = Path(folder)
    out = []
    for entry in research.Ledger(target / research.LEDGER_FILE).entries():
        path = target / "results" / f"{entry['id']}.json"
        record = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        spec = record.get("spec") or {}
        out.append({"id": entry["id"], "kind": entry.get("kind"),
                    "groups": spec.get("groups"), "fixed": spec.get("fixed"),
                    "grid": spec.get("grid"),
                    "verdict": (record.get("test") or {}).get("verdict", "unknown")})
    return out


def propose_grids(gateway: LLMGateway, folder: Path | str, *, today: date,
                  book: Sequence[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
    """Ask the model for up to five grids.  Returns validated grid
    specifications; the attempt is in the audit log whatever happens."""
    tested = earlier_tests(folder)
    pending = sorted(path.stem for path in (Path(folder) / "proposed").glob("*.json"))
    taken = [item["id"] for item in tested] + pending
    context = {
        "templates": {kind: {"side": item["side"], "what_it_does": item["about"],
                             "parameter_ranges": {name: list(bounds) for name, bounds
                                                  in item["params"].items()}}
                      for kind, item in research.TEMPLATES.items()},
        "instrument_groups": {"index_etf": "SPY, QQQ, IWM, DIA", "sector_etf": "nine US sector "
                              "ETFs plus any extra ETFs a grid names",
                              "stock": "about ninety large caps of the January 2016 vintage"},
        "extra_etfs": EXTRA_ETFS, "max_variants_per_grid": research.MAX_VARIANTS,
        "sleeves_in_the_book": list(book), "tested": tested, "ids_already_used": taken,
    }
    outcome = gateway.call(
        job="research_grids", template=GRIDS, links={"ledger": research.LEDGER_FILE},
        payload={"context": context, "max_grids": MAX_GRIDS}, json_schema=GRIDS_SCHEMA,
        validate=lambda data: validate_grids(data, today=today, taken=taken))
    if not outcome.ok:
        raise GridProposalError(f"the proposal call ended as {outcome.status} "
                                f"(audit row {outcome.seq})")
    return outcome.data


def write_proposals(grids: Sequence[Mapping[str, Any]], folder: Path | str) -> list[Path]:
    """Store each proposal as ``<folder>/proposed/<id>.json`` for a person to review."""
    target = Path(folder) / "proposed"
    target.mkdir(parents=True, exist_ok=True)
    paths = []
    for raw in grids:
        path = target / f"{raw['id']}.json"
        path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        paths.append(path)
    return paths
