"""HiThink statements through the same tool and evidence path used by research."""

from datetime import date, datetime
import json
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from backtest.loaders import hithink_client as client
from src.agent.grounding import GroundingLedger
from src.config.limits import TOOL_RESULT_LIMIT
from src.tools import financial_statements_tool as financials


def _stamp(day):
    return int(datetime.fromisoformat(day).replace(tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)


def _row(end="2024-12-31", filed="2025-03-28", period="annual", **values):
    day = date.fromisoformat(end)
    return {
        "thscode": "002798.SZ",
        "ticker": "002798",
        "period": period,
        "fiscal_year": day.year,
        "fiscal_period": "FY" if period == "annual" else f"Q{day.month // 3}",
        "period_end_ms": _stamp(end),
        "report_date_ms": _stamp(filed),
        "currency": "CNY",
        **values,
    }


@pytest.fixture
def provider(monkeypatch):
    get = Mock()
    monkeypatch.setattr(client, "is_configured", lambda: True)
    monkeypatch.setattr(client, "get_data", get)
    return get


def _request(code="002798.SZ", **kwargs):
    raw = financials.FinancialStatementsTool().execute(code=code, **kwargs)
    assert len(raw) <= TOOL_RESULT_LIMIT
    return json.loads(raw)


@pytest.mark.parametrize(("statement", "route", "field", "value"), [
    ("balance", "balance-sheets", "total_debt", 123_456_789),
    ("income", "income-statements", "basic_eps", 0.31),
    ("cashflow", "cash-flow-statements", "invest_cash_flow_net", -804_329),
])
def test_native_reporting_dates_numbers_and_units(provider, statement, route, field, value):
    provider.return_value = {"item": [_row(**{field: value})]}
    result = _request(statement=statement)
    provider.assert_called_once_with(
        "/api/a-share/financials/" + route,
        {"thscode": "002798.SZ", "period": "annual", "limit": 20},
    )
    assert result["ok"] and result["source"] == "hithink" and result["market"] == "a_share"
    [period] = result["data"]["002798.SZ"]["periods"]
    assert period["REPORT_DATE"] == "2024-12-31"
    assert period["NOTICE_DATE"] == "2025-03-28"
    assert period[field] == value
    assert period["_units"][field] == ("CNY/share" if field == "basic_eps" else "CNY")


def test_indicators_use_the_selected_disclosed_report_not_the_current_quarter(provider, tmp_path):
    periods = [
        _row("2024-12-31", "2025-03-28", "quarterly"),
        _row("2025-03-31", "2025-04-29", "quarterly"),
        _row("2025-06-30", "2088-08-16", "quarterly"),
        _row("2025-09-30", "2025-10-21", "quarterly", report_date_ms=None),
    ]
    provider.side_effect = [
        {"item": periods},
        {"thscode": "002798.SZ", "report": "2025-1", "abilities": [
            {"ability": "profitability", "indicators": [
                {"index_id": "sale_gross_margin", "value": "89.12000000"},
                {"index_id": "index_weighted_avg_roe", "value": None},
            ]},
            {"ability": "solvency", "indicators": [
                {"index_id": "current_ratio", "value": "0.0"},
            ]},
        ]},
        {"item": periods},
        {"thscode": "002798.SZ", "report": "2024-4", "abilities": [
            {"ability": "growth", "indicators": [
                {"index_id": "operating_income_yoy_growth_ratio", "value": "-13.04"},
            ]},
        ]},
        {"item": periods},
    ]
    result = _request(period="quarter")
    assert result["paging"] == {"total": 2, "returned": 1, "complete": False, "offset": 0, "next_offset": 1}
    [first] = result["data"]["002798.SZ"]["periods"]
    assert first["REPORT_DATE"] == "2025-03-31"
    assert first["sale_gross_margin"] == 89.12
    assert first["_raw"]["sale_gross_margin"] == "89.12000000"
    assert first["index_weighted_avg_roe"] is None and first["current_ratio"] == 0
    assert first["_units"]["sale_gross_margin"] == "%" and first["_units"]["current_ratio"] == "ratio"
    ledger = GroundingLedger(run_dir=tmp_path, user_message="分析 002798.SZ")
    ledger.ingest_tool_result(tool_name="get_financial_statements", arguments={"code": "002798.SZ"},
                              call_id="financials", result=json.dumps(result), success=True)
    [margin] = [row for row in ledger._evidence if row.field.endswith(".sale_gross_margin")]
    assert (margin.symbol, margin.source, margin.value, margin.timestamp) == (
        "002798.SZ", "hithink", 89.12, "2025-04-29T00:00:00+08:00",
    )

    page2 = _request(period="quarter", source=result["source"], offset=result["paging"]["next_offset"])
    assert page2["paging"]["complete"]
    assert page2["data"]["002798.SZ"]["periods"][0]["operating_income_yoy_growth_ratio"] == -13.04
    assert _request(period="quarter", offset=2)["data"]["002798.SZ"]["periods"] == []
    assert [args.args[1]["report"] for args in provider.call_args_list if args.args[0].endswith("/indicators")] == [
        "2025-1", "2024-4",
    ]


def test_complete_statement_pages_cover_the_recent_reports_once(provider):
    fields = {
        "operating_income": 174144000000, "operating_costs": 13000000000, "operating_expenses": 50000000000,
        "sales_fee": 5000000000, "manage_fee": 9000000000, "research_and_development_expenses": None,
        "operating_profit": 124000000000, "interest_expenses": 0, "profit_total": 124000000000,
        "income_tax_expense": 31000000000, "net_profit": 93000000000,
        "parent_holder_net_profit": 86000000000, "basic_eps": 68.5,
    }
    provider.return_value = {"item": [
        _row(f"{year}-12-31", f"{year+1}-03-28", **fields) for year in range(2005, 2025)
    ]}
    seen = []
    offset = 0
    while offset is not None:
        result = _request(statement="income", source="hithink", offset=offset)
        assert result["ok"] and result["paging"]["total"] == 20
        for row in result["data"]["002798.SZ"]["periods"]:
            assert row["research_and_development_expenses"] is None and row["interest_expenses"] == 0
            seen.append(row["REPORT_DATE"])
        offset = result["paging"]["next_offset"]
    assert seen == [f"{year}-12-31" for year in range(2024, 2004, -1)]


@pytest.mark.parametrize("bad", [
    {"thscode": "600519.SH"}, {"ticker": "000858"}, {"currency": "USD"},
    {"period": "quarterly"}, {"fiscal_year": 2023},
    {"fiscal_period": "Q1"}, {"report_date_ms": None}, {"period_end_ms": _stamp("2024-09-30")},
    {"report_date_ms": _stamp("2024-03-16")}, {"operating_income": float("inf")},
])
def test_invalid_report_cannot_substitute_a_different_issuer_or_unavailable_numbers(provider, bad):
    provider.return_value = {"item": [_row(operating_income=100) | bad]}
    result = _request(statement="income", source="hithink")
    assert result["ok"] is False and result["source"] == "hithink"


@pytest.mark.parametrize("bad", [
    {"thscode": "600519.SH"}, {"report": "2025-2"}, {"abilities": []},
    {"abilities": [{"indicators": [{"index_id": "cash_ratio", "value": "NaN"}]}]},
])
def test_invalid_indicators_fail_closed(provider, bad):
    provider.side_effect = [{"item": [_row()]}, {
        "thscode": "002798.SZ", "report": "2024-4",
        "abilities": [{"indicators": [{"index_id": "cash_ratio", "value": "1.23"}]}],
    } | bad]
    assert not _request(source="hithink")["ok"]


@pytest.mark.parametrize("error_code", ["missing_key", "invalid_key", "forbidden", "no_data", "rate_limited"])
def test_explicit_failure_and_auto_fallback_preserve_the_provider(provider, monkeypatch, error_code):
    provider.side_effect = client.HithinkError(error_code)
    eastmoney = Mock(return_value={"periods": [{"REPORT_DATE": "2024-12-31", "NETPROFIT": 9}]})
    monkeypatch.setattr(financials, "_fetch_eastmoney_statement", eastmoney)
    result = _request(source="hithink")
    assert not result["ok"] and result["error_code"] == error_code
    assert result["source"] == "hithink"
    eastmoney.assert_not_called()
    result = _request()
    assert result["ok"] and result["source"] == "eastmoney"
    assert result["fallback_from"] == "hithink" and result["fallback_reason"] == error_code
    assert len(result["data"]["002798.SZ"]["periods"]) == 1
    eastmoney.assert_called_once()


def test_pinning_legacy_source_and_unconfigured_auto_do_not_contact_hithink(provider, monkeypatch):
    eastmoney = Mock(return_value={"periods": []})
    monkeypatch.setattr(financials, "_fetch_eastmoney_statement", eastmoney)
    assert _request(source="eastmoney")["source"] == "eastmoney"
    assert _request("00700.HK")["source"] == "eastmoney"
    monkeypatch.setattr(client, "is_configured", lambda: False)
    assert _request()["source"] == "eastmoney"
    for code in ["AAPL.US", "00700.HK", "600519.SZ"]:
        assert not _request(code, source="hithink")["ok"]
    assert not _request(offset="typo")["ok"]
    assert not _request(source="unsupported")["ok"]
    provider.assert_not_called()
