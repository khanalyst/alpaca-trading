"""Research grids proposed by the model: strict validation, review files, audit."""

from __future__ import annotations

import json
from datetime import date

import pytest

from book import research
from book.analyst.audit import AuditLog
from book.analyst.gateway import LLMGateway
from book.analyst.grids import (GridProposalError, propose_grids, earlier_tests,
                                validate_grids, write_proposals)
from tests.test_analyst_fixtures import LLM, FakeClock, FakeProvider

TODAY = date(2026, 12, 28)
ITEM = {"id": "gold_trend", "title": "Trend following in gold and bonds",
        "rationale": "Safe-haven flows persist for months.", "kind": "trend_follow",
        "groups": ["sector_etf"], "extra_etfs": ["GLD", "TLT"], "size_multiplier": 0.5,
        "parameters": [{"name": "lookback_days", "values": [63, 126]},
                       {"name": "trend_sma", "values": [200]}]}


def _gateway(tmp_path, script) -> LLMGateway:
    return LLMGateway(FakeProvider(script), AuditLog(tmp_path / "audit.sqlite3"), LLM, FakeClock())


def test_a_valid_proposal_becomes_a_grid_with_windows_set_by_the_code():
    (raw,) = validate_grids({"grids": [ITEM]}, today=TODAY)
    assert raw["origin"] == "model"
    assert raw["fixed"] == {"trend_sma": 200.0} and raw["grid"] == {"lookback_days": [63.0, 126.0]}
    assert raw["universe"] == {"extra_etfs": {"GLD": "Gold", "TLT": "Treasuries long"}}
    assert raw["in_sample"] == ["2003-01-02", "2015-12-31"]
    assert raw["holdout"] == ["2016-01-04", "2026-12-28"]
    grid = research.grid_from_mapping(raw)                 # and it loads as a grid file
    assert len(grid.variants) == 2
    stock = {**ITEM, "id": "stock_trend", "groups": ["stock"], "extra_etfs": []}
    (raw,) = validate_grids({"grids": [stock]}, today=TODAY)
    assert raw["in_sample"] == ["2016-01-04", "2020-12-31"] and "universe" not in raw


@pytest.mark.parametrize("change, fragment", [
    ({"kind": "martingale"}, "kind must be one of"),
    ({"parameters": [{"name": "lookback_days", "values": [63, 9000]},
                     {"name": "trend_sma", "values": [200]}]}, "outside"),
    ({"parameters": [{"name": "leverage", "values": [2, 3]}]}, "has no parameter"),
    ({"parameters": [{"name": "lookback_days", "values": [63]},
                     {"name": "trend_sma", "values": [200]}]}, "sweep at least one"),
    ({"extra_etfs": ["BTC"]}, "extra_etfs must be one of"),
    ({"groups": ["index_etf"]}, "not in groups"),
    ({"groups": ["crypto"]}, "groups must be one of"),
    ({"size_multiplier": 3}, "size_multiplier"),
    ({"id": "taken"}, "already used"),
    ({"in_sample": ["2016-01-01", "2026-01-01"]}, "exactly the keys"),   # no window choice
    ({"holdout_alpha_t": 4.2}, "exactly the keys"),                      # no smuggled result
])
def test_an_unusable_proposal_is_refused(change, fragment):
    with pytest.raises(ValueError, match=fragment):
        validate_grids({"grids": [{**ITEM, **change}]}, today=TODAY, taken=["taken"])


def test_reply_shape_and_duplicates_are_checked():
    with pytest.raises(ValueError, match="1 to 5"):
        validate_grids({"grids": []}, today=TODAY)
    with pytest.raises(ValueError, match="1 to 5"):
        validate_grids({"grids": [{**ITEM, "id": f"g{n}"} for n in range(6)]}, today=TODAY)
    with pytest.raises(ValueError, match="already used"):
        validate_grids({"grids": [ITEM, ITEM]}, today=TODAY)


def test_proposals_are_audited_written_for_review_and_test_nothing(tmp_path):
    folder = tmp_path / "research"
    ledger = research.Ledger(folder / research.LEDGER_FILE)
    ledger.charge({"id": "old_grid", "kind": "dip_buy", "variants": 4, "p_value": 0.4})
    (folder / "results").mkdir()
    (folder / "results" / "old_grid.json").write_text(json.dumps({
        "spec": {"groups": ["index_etf"], "grid": {"rsi_below": [5, 10]}},
        "test": {"verdict": "rejected", "alpha_t": 0.2}}))
    assert earlier_tests(folder) == [{
        "id": "old_grid", "kind": "dip_buy", "groups": ["index_etf"], "fixed": None,
        "grid": {"rsi_below": [5, 10]}, "verdict": "rejected"}]

    gateway = _gateway(tmp_path, [{"grids": [ITEM]}])
    proposals = propose_grids(gateway, folder, today=TODAY,
                              book=[{"name": "etf_dip_buy", "kind": "dip_buy"}])
    (path,) = write_proposals(proposals, folder)
    assert path == folder / "proposed" / "gold_trend.json"
    assert research.load_grid(path).origin == "model"
    row = gateway.audit.rows()[0]
    assert row["job"] == "research_grids" and row["status"] == "ok"
    request = json.loads(row["request_json"])
    assert "old_grid" in request["user"] and "trend_follow" in request["user"]
    assert "alpha_t" not in request["user"]        # the model sees verdicts, not statistics
    assert len(ledger.entries()) == 1              # proposing tests nothing

    # A pending proposal's id is taken for the next call.
    again = _gateway(tmp_path / "second", [{"grids": [ITEM]}])
    with pytest.raises(GridProposalError, match="ended as"):
        propose_grids(again, folder, today=TODAY)
    assert again.audit.rows()[0]["status"] != "ok"
