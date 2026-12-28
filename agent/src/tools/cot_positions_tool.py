"""Read disaggregated futures-only Commitments of Traders from CFTC Public Reporting."""

from __future__ import annotations

from datetime import date, datetime, timezone
import json
import re
from typing import Any

from backtest.loaders._http import throttled_get_json
from src.agent.tools import BaseTool

_DATA_URL = "https://publicreporting.cftc.gov/resource/72hh-3qpy.json"
_CODE = "cftc_contract_market_code"
_NAME = "market_and_exchange_names"
_DATE = "report_date_as_yyyy_mm_dd"
_LONG = "m_money_positions_long_all"
_SHORT = "m_money_positions_short_all"
_REPORT = "CFTC Disaggregated Futures Only"
_SCHEDULE = "https://www.cftc.gov/MarketReports/CommitmentsofTraders/ReleaseSchedule/index.htm"


def _read(params: dict) -> list:
    rows = throttled_get_json(_DATA_URL, host_key="cftc", min_interval=0.4, timeout=12, params=params)
    if not isinstance(rows, list):
        raise ValueError("CFTC did not return a row set")
    return rows


def _lookup(market: str, end: str | None) -> list[dict]:
    # Search by reported commodity or exchange-qualified name. Return official
    # codes when multiple contracts match, including distinct mini contracts.
    text = market.upper().replace("'", "''")
    where = f"(upper(commodity_name)='{text}' OR starts_with(upper({_NAME}),'{text}'))"
    if end:
        where += f" AND {_DATE} <= '{end}T00:00:00.000'"
    rows = _read({
        "$select": f"{_CODE},{_NAME},max({_DATE}) as latest", "$where": where,
        "$group": f"{_CODE},{_NAME}", "$order": "latest DESC," + _NAME, "$limit": 30,
    })
    return [{"contract_code": r[_CODE], "market": r[_NAME], "latest_position_date": r["latest"][:10]}
            for r in rows if isinstance(r, dict) and re.fullmatch(r"[A-Z0-9]{6}", str(r.get(_CODE, "")))
            and r.get(_NAME) and r.get("latest")]


class CotPositionsTool(BaseTool):
    background_safe = True
    name = "get_cot_positions"
    description = (
        "CFTC weekly Commitments of Traders (COT) for physical commodity futures. Reads published "
        "futures-only managed-money long/short/net positions in contracts and open interest, for "
        "positioning/crowding analysis. Pass a six-character CFTC contract market code (COMEX gold "
        "088691, CBOT corn 002602) or discover by commodity/exchange name in English. For a historical "
        "percentile request enough weeks and compare like-for-like contracts. Report dates are position "
        "dates, not publication dates. Does not cover TFF financial futures, options, or today's live positioning."
    )
    parameters = {
        "type": "object", "properties": {
            "contract_code": {"type": "string", "description": "Official six-character CFTC code with leading zeroes."},
            "market": {"type": "string", "description": "English CFTC commodity or market name when the code is unknown."},
            "end_date": {"type": "string", "description": "Optional latest position date, YYYY-MM-DD (not a publication cutoff)."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 520, "default": 12,
                      "description": "Most recent reporting weeks; 52 or more for a historical comparison."},
        },
    }

    def execute(self, **kwargs: Any) -> str:
        code = str(kwargs.get("contract_code") or "").strip().upper()
        market = str(kwargs.get("market") or "").strip()
        end = kwargs.get("end_date") or None
        try:
            if end is not None:
                end = date.fromisoformat(str(end)).isoformat()
            limit = max(1, min(520, int(kwargs.get("limit", 12))))
        except (ValueError, TypeError, OverflowError):
            return self._error("Expected an ISO end_date and integer limit.")
        if code and not re.fullmatch(r"[A-Z0-9]{6}", code):
            return self._error("Invalid CFTC contract_code: preserve all six characters, including leading zeroes.")
        if not code and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .&/',()-]{0,99}", market):
            return self._error("Supply a CFTC contract_code or an English commodity/market name.")
        try:
            if not code:
                candidates = _lookup(market, end)
                if not candidates:
                    return self._error(f"No CFTC disaggregated futures-only contracts match {market!r}.")
                if len(candidates) > 1:
                    return json.dumps({"ok": True, "source": "cftc", "source_url": _DATA_URL,
                                       "status": "select_contract", "candidates": candidates,
                                       "next_action": "Select the intended market and call again with contract_code."})
                code = candidates[0]["contract_code"]
            where = f"{_CODE} = '{code}'"
            if end:
                where += f" AND {_DATE} <= '{end}T00:00:00.000'"
            rows = _read({"$select": ",".join([_CODE, _NAME, _DATE, _LONG, _SHORT, "open_interest_all"]),
                          "$where": where, "$order": f"{_DATE} DESC", "$limit": limit})
        except Exception as exc:
            return self._error(f"CFTC public reporting request failed: {type(exc).__name__}: {exc}")

        observations = []
        market_name = None
        for r in rows:
            if not isinstance(r, dict) or r.get(_CODE) != code:
                continue
            try:
                day = date.fromisoformat(r[_DATE].split("T", 1)[0]).isoformat()
                long = int(r[_LONG])
                short = int(r[_SHORT])
                if min(long, short) < 0 or (end and day > end):
                    continue
                interest = r.get("open_interest_all")
                row = {"date": day, "value": long - short, "long": long, "short": short,
                       "open_interest": int(interest) if interest is not None else None}
            except (AttributeError, KeyError, ValueError, TypeError):
                continue
            if market_name is None:
                market_name = r.get(_NAME)
            observations.append(row)
        if not observations:
            return self._error(f"No usable published managed-money observations for contract {code} in this window.")
        return json.dumps({
            "ok": True, "source": "cftc", "source_url": f"{_DATA_URL}?{_CODE}={code}",
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
            "data": {"series_id": code, "title": f"{market_name or code} managed money net futures positions",
                     "report": _REPORT, "market": market_name, "field": "managed_money_net", "unit": "contracts",
                     "frequency": "weekly", "observations": sorted(observations, key=lambda row: row["date"]),
                     "count": len(observations), "publication_date": None, "release_schedule": _SCHEDULE,
                     "scope": "Futures only; managed money net contracts. Position date, published later.",
                     "date_basis": "Positions as of report date. Published later; historical publication "
                                   "timestamps are not supplied. Values reflect the current public vintage."},
        }, ensure_ascii=False)

    @staticmethod
    def _error(message: str) -> str:
        return json.dumps({"ok": False, "source": "cftc", "error": message})
