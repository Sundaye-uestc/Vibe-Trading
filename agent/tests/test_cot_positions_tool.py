import json

from src.tools import cot_positions_tool as cot


def test_exact_market_code_preserves_contract_scope_and_publication_lag(monkeypatch):
    def read(params):
        assert "002602" in params["$where"] and "2026-11-24" in params["$where"]
        assert params["$limit"] == 5
        base = {cot._CODE: "002602", cot._NAME: "CORN - CHICAGO BOARD OF TRADE", cot._DATE: "2026-11-17T00:00:00",
                cot._LONG: "100", cot._SHORT: "60", "open_interest_all": "350"}
        return [dict(base, cftc_contract_market_code="088691"), base,
                dict(base, report_date_as_yyyy_mm_dd="2026-11-10", m_money_positions_long_all="80"),
                dict(base, report_date_as_yyyy_mm_dd="2026-12-08"), dict(base, m_money_positions_short_all=None)]
    monkeypatch.setattr(cot, "_read", read)
    out = json.loads(cot.CotPositionsTool().execute(contract_code="002602", end_date="2026-11-24", limit=5))
    assert out["ok"] and out["source_url"].endswith("=002602")
    data = out["data"]
    assert data["series_id"] == "002602" and data["unit"] == "contracts"
    assert [row["value"] for row in data["observations"]] == [20, 40]
    assert data["publication_date"] is None
    assert data["observations"][-1] == {"date": "2026-11-17", "long": 100, "short": 60, "value": 40, "open_interest": 350}


def test_multiple_contracts_require_selection(monkeypatch):
    monkeypatch.setattr(cot, "_read", lambda _: [
        {cot._CODE: "002602", cot._NAME: "CORN", "latest": "2026-11-17"},
        {cot._CODE: "002603", cot._NAME: "MINI CORN", "latest": "2011-05-31"},
    ])
    result = json.loads(cot.CotPositionsTool().execute(market="corn"))
    assert result["status"] == "select_contract"
    assert [c["contract_code"] for c in result["candidates"]] == ["002602", "002603"]
    assert "data" not in result


def test_single_matching_market_reads_history(monkeypatch):
    queries = []
    def read(params):
        queries.append(params)
        if "$group" in params:
            return [{cot._CODE: "06765A", cot._NAME: "WTI", "latest": "2026-11-17"}]
        return [{cot._CODE: "06765A", cot._NAME: "WTI", cot._DATE:"2026-11-17", cot._LONG:"17", cot._SHORT:"20"}]
    monkeypatch.setattr(cot, "_read", read)
    data = json.loads(cot.CotPositionsTool().execute(market="WTI"))["data"]
    assert data["observations"][0]["value"] == -3 and len(queries) == 2


def test_bad_request_and_failed_fetch_do_not_report_observations(monkeypatch):
    for args in [{"contract_code":"12345"}, {"market":"https://test.invalid"}, {"market":"Corn","end_date":"bad"}]:
        assert not json.loads(cot.CotPositionsTool().execute(**args))["ok"]
    monkeypatch.setattr(cot, "_read", lambda _: [])
    assert not json.loads(cot.CotPositionsTool().execute(contract_code="999999"))["ok"]
