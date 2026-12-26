"""Normalize the HiThink consolidated statements and single-report indicators."""

from __future__ import annotations

from datetime import date, datetime, timezone
import math
from typing import Any

from backtest.loaders import hithink_client as client

_PREFIX = "/api/a-share/financials/"
_PATHS = {
    "balance": "balance-sheets",
    "income": "income-statements",
    "cashflow": "cash-flow-statements",
}
# Exclude identifiers/timestamps and future, untyped metadata from monetary fields.
_FIELDS = {
    "income": (
        "operating_income", "operating_costs", "operating_expenses", "sales_fee",
        "manage_fee", "research_and_development_expenses", "operating_profit",
        "interest_expenses", "profit_total", "income_tax_expense", "net_profit",
        "parent_holder_net_profit", "basic_eps",
    ),
    "balance": (
        "assets_total", "total_current_assets", "non_current_nets_total", "cash",
        "accounts_receivable", "total_debt", "holder_equity_total",
    ),
    "cashflow": (
        "act_cash_flow_net", "invest_cash_flow_net", "financing_cash_flow_net",
        "pay_fixed_assets_etc_cash", "pay_dividends_profits_interest_cash",
        "cash_equivalents_net_addition",
    ),
}
_INDICATOR_UNITS = {
    "total_assets_growth_ratio": "%",
    "net_profit_yoy_growth_ratio": "%",
    "operating_income_yoy_growth_ratio": "%",
    "operating_profit_yoy_growth_ratio": "%",
    "sale_gross_margin": "%",
    "sale_net_interest_ratio": "%",
    "total_assets_net_ratio": "%",
    "index_deduct_weighted_avg_roe": "%",
    "index_weighted_avg_roe": "%",
    "current_ratio": "ratio",
    "quick_ratio": "ratio",
    "assets_debt_ratio": "%",
    "cash_ratio": "%",
    "earned_interest_multiple": "times",
    "long_term_debt_equity_ratio": "ratio",
    "total_assets_turnover_ratio": "times",
    "inventory_turnover_ratio": "times",
    "current_assets_turnover_ratio": "times",
    "receive_account_turnover_ratio": "times",
    "cash_operating_index": "index",
    "operating_cash_flow_net_divide_income": "%",
    "net_profit_cash_content": "ratio",
    "operating_cash_net_yoy_growth_ratio": "%",
    "cash_meet_invest_ratio": "ratio",
}
_LIMIT = 20  # Maximum number of recent periods supported by the single-code feed.


def _record(item: dict, symbol: str, cadence: str, now: datetime) -> dict | None:
    """Keep fiscal and disclosure dates distinct; never infer a publication date."""
    if (not isinstance(item, dict) or item.get("thscode") != symbol
            or item.get("ticker", symbol[:6]) != symbol[:6]
            or item.get("period") != cadence or item.get("currency") != "CNY"):
        raise client.HithinkError()
    end = client.shanghai_timestamp(item.get("period_end_ms"))
    filed = client.shanghai_timestamp(item.get("report_date_ms"))
    if not end or not filed or filed < end or datetime.fromisoformat(filed) > now:
        return None
    day = date.fromisoformat(end[:10])
    quarter = day.month // 3
    fiscal_periods = {"FY", "Q4"} if quarter == 4 else {f"Q{quarter}"}
    if (day.strftime("%m-%d") not in {"03-31", "06-30", "09-30", "12-31"}
            or (cadence == "annual" and quarter != 4)
            or item.get("fiscal_year") != day.year
            or item.get("fiscal_period") not in fiscal_periods):
        raise client.HithinkError()
    return {
        "SECUCODE": symbol, "REPORT_DATE": day.isoformat(), "NOTICE_DATE": filed[:10],
        "as_of": filed, "CURRENCY": "CNY", "FISCAL_YEAR": day.year,
        "FISCAL_PERIOD": item["fiscal_period"],
    }


def _indicators(symbol: str, record: dict) -> None:
    """Indicators have no disclosure timestamp. Use a published statement as the index."""
    end = date.fromisoformat(record["REPORT_DATE"])
    report = f"{end.year}-{end.month // 3}"
    data = client.get_data(_PREFIX + "indicators", {"thscode": symbol, "report": report})
    if data.get("thscode") != symbol or data.get("report") != report or not isinstance(data.get("abilities"), list):
        raise client.HithinkError()

    raw = {}
    for ability in data["abilities"]:
        if not isinstance(ability, dict) or not isinstance(ability.get("indicators"), list):
            raise client.HithinkError()
        for metric in ability["indicators"]:
            if not isinstance(metric, dict) or not isinstance(metric.get("index_id"), str):
                raise client.HithinkError()
            key = metric["index_id"]
            if key not in _INDICATOR_UNITS:
                continue
            if key in raw or "value" not in metric:
                raise client.HithinkError()
            value = metric["value"]
            if value is not None and (not isinstance(value, str) or len(value) > 64):
                raise client.HithinkError()
            raw[key] = value
            record[key] = None if value is None else float(value)
            if value is not None and not math.isfinite(record[key]):
                raise client.HithinkError()
    if not any(value is not None for value in raw.values()):
        raise client.HithinkError("no_data")
    record["_units"] = {key: _INDICATOR_UNITS[key] for key in raw}
    record["_raw"] = raw


def fetch_statement(code: str, *, statement: str, period: str, offset: int) -> dict[str, Any]:
    """Return a stable recent-period index, populating only the requested indicator page."""
    symbol = client.stock_code(code)
    cadence = "annual" if period == "annual" else "quarterly"
    path = _PATHS["income" if statement == "indicators" else statement]
    data = client.get_data(_PREFIX + path, {"thscode": symbol, "period": cadence, "limit": _LIMIT})
    items = data.get("item")
    if not isinstance(items, list):
        raise client.HithinkError()

    now = datetime.now(timezone.utc)
    by_end = {}
    for item in items:
        record = _record(item, symbol, cadence, now)
        if record is None:
            continue
        if statement != "indicators":
            values = {key: item[key] for key in _FIELDS[statement] if key in item}
            if not any(v is not None for v in values.values()):
                continue
            for value in values.values():
                if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
                    raise client.HithinkError()
            record.update(values)
            record["_units"] = {key: "CNY/share" if key == "basic_eps" else "CNY" for key in values}
        end = record["REPORT_DATE"]
        prior = by_end.get(end)
        if prior and record["as_of"] == prior["as_of"] and record != prior:
            raise client.HithinkError()
        if prior is None or record["as_of"] > prior["as_of"]:
            by_end[end] = record

    if not by_end:
        raise client.HithinkError("no_data")
    periods = [by_end[end] for end in sorted(by_end, reverse=True)]
    if statement == "indicators" and offset < len(periods):
        _indicators(symbol, periods[offset])
    return {
        "periods": periods,
        "history_limit": _LIMIT,
        "date_basis": (
            "REPORT_DATE is fiscal end. NOTICE_DATE/as_of is the income statement disclosure, "
            "not an indicator revision timestamp."
            if statement == "indicators" else
            "REPORT_DATE is fiscal end. NOTICE_DATE/as_of is disclosure. Consolidated figures as reported."
        ),
    }
