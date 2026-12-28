"""Read-only tool: FRED macroeconomic time series (St. Louis Fed).

Uses the official public graph CSV for keyless calls and the existing FRED
REST API when an operator has configured a key. Observation dates and
publication timestamps have different meanings in macroeconomic data.
"""

from __future__ import annotations

import csv
from datetime import date, datetime, timezone
from html import unescape
from io import StringIO
import json
import math
import re
from typing import Any

from requests import HTTPError
from requests.utils import default_user_agent

from backtest.loaders._http import resolve_min_interval, throttled_get, throttled_get_json
from src.agent.tools import BaseTool
from src.config.accessor import get_env_config

_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
_SERIES_PAGE = "https://fred.stlouisfed.org/series/"

# FRED series-observations endpoint. The response carries an ``observations``
# array of ``{date, value}`` records (value is a string; "." marks a gap).
_OBSERVATIONS_URL = "https://api.stlouisfed.org/fred/series/observations"

_FRED_HOST_KEY = "fred"
_FRED_MIN_INTERVAL_ENV = "VIBE_TRADING_FRED_MIN_INTERVAL"
_FRED_DEFAULT_MIN_INTERVAL = 0.6
_FRED_TIMEOUT_S = 15.0

# Hard cap on returned observations so a long daily series cannot bloat the
# payload. The most recent observations are kept when the cap is exceeded.
_DEFAULT_LIMIT = 2000
_MAX_LIMIT = 5000

# FRED's sentinel for a missing value within an otherwise valid series.
_MISSING_VALUE = "."


class FredMacroTool(BaseTool):
    """Fetch a single FRED macroeconomic time series from the St. Louis Fed."""

    background_safe = True
    name = "get_macro_series"
    description = (
        "Fetch a FRED macroeconomic time series from the St. Louis Fed: dated "
        "observations of indicators such as CPI (CPIAUCSL), unemployment "
        "(UNRATE), real GDP (GDPC1), the federal funds rate (FEDFUNDS), or the "
        "10-year nominal Treasury yield (DGS10), 10-year real yield (DFII10), "
        "10-year breakeven inflation (T10YIE), and the Fed broad trade-weighted dollar index "
        "(DTWEXBGS, distinct from ICE DXY). Public observations, no API key needed. "
        "Dates refer to the observation period; the data are the current published vintage. "
        'Example: {"series_id": "CPIAUCSL", "start_date": "2020-01-01", '
        '"end_date": "2024-12-31"}.'
    )
    parameters = {
        "type": "object",
        "properties": {
            "series_id": {
                "type": "string",
                "description": (
                    "FRED series identifier, a short uppercase code such as "
                    "'CPIAUCSL', 'UNRATE', 'GDPC1', 'FEDFUNDS' or 'DGS10'."
                ),
            },
            "start_date": {
                "type": "string",
                "description": (
                    "Inclusive start of the observation window, YYYY-MM-DD. "
                    "Omit for the full available history."
                ),
            },
            "end_date": {
                "type": "string",
                "description": (
                    "Inclusive end of the observation window, YYYY-MM-DD. "
                    "Omit for observations through the latest available date."
                ),
            },
            "limit": {
                "type": "integer",
                "description": (
                    "Maximum number of most-recent observations to return "
                    f"(1-{_MAX_LIMIT}). Defaults to {_DEFAULT_LIMIT}."
                ),
                "default": _DEFAULT_LIMIT,
            },
        },
        "required": ["series_id"],
    }

    def execute(self, **kwargs: Any) -> str:
        raw_id = kwargs.get("series_id")
        series_id = raw_id.strip().upper() if isinstance(raw_id, str) else ""
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9_.-]{0,79}", series_id):
            return _error("A valid FRED series_id is required (one series per call).")
        start = _clean_date(kwargs.get("start_date"))
        end = _clean_date(kwargs.get("end_date"))
        if ((kwargs.get("start_date") and not start) or (kwargs.get("end_date") and not end)
                or (start and end and start > end)):
            return _error("Invalid observation window: use ISO dates with start_date <= end_date.")

        api_key = get_env_config().data.fred_api_key
        http_options = {
            "host_key": _FRED_HOST_KEY,
            "headers": {"User-Agent": default_user_agent()},
            "min_interval": resolve_min_interval(_FRED_MIN_INTERVAL_ENV, _FRED_DEFAULT_MIN_INTERVAL),
            "timeout": _FRED_TIMEOUT_S,
        }
        transport = "rest" if api_key else "graph_csv"
        rejected_status = None
        try:
            if api_key:
                params = {"series_id": series_id, "api_key": api_key, "file_type": "json"}
                if start:
                    params["observation_start"] = start
                if end:
                    params["observation_end"] = end
                try:
                    payload = throttled_get_json(_OBSERVATIONS_URL, params=params, **http_options)
                    observations = _parse_observations(payload)
                except HTTPError as exc:
                    rejected_status = getattr(exc.response, "status_code", None)
                    # FRED returns 400 for invalid API keys. Use the same
                    # public series/window and never forward the rejected key.
                    if rejected_status not in {400, 401, 403}:
                        raise
                    transport = "graph_csv"
            if transport == "graph_csv":
                observations = _csv_observations(series_id, start, end, http_options)
                if observations is None:
                    return _error(f"FRED CSV did not identify the requested series '{series_id}'.")
        except Exception as exc:
            # Library exceptions can contain credential-bearing URLs.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            detail = f"HTTP {status}" if status else type(exc).__name__
            if rejected_status in {400, 401, 403}:
                detail = f"REST returned HTTP {rejected_status}; public CSV: {detail}"
            return _error(f"fred observations request failed for {series_id}: {detail}")

        observations = sorted((row for row in observations
                               if (not start or row["date"] >= start) and (not end or row["date"] <= end)),
                              key=lambda row: row["date"])
        # A trailing holiday or pending release must not displace the latest
        # measured value when a caller asks for limit=1.
        latest_missing_date = observations[-1]["date"] if observations and observations[-1]["value"] is None else None
        while observations and observations[-1]["value"] is None:
            observations.pop()
        capped = observations[-_clamp_limit(kwargs.get("limit", _DEFAULT_LIMIT)):]
        if not capped:
            return _error(f"no observations found for series '{series_id}' in this window")

        page_url = _SERIES_PAGE + series_id
        metadata = _series_metadata(page_url, http_options)
        return json.dumps({
            "ok": True, "market": "US", "source": "fred", "source_url": page_url,
            "transport": transport, "retrieved_at": datetime.now(timezone.utc).isoformat(),
            **({"fallback_from": f"rest_http_{rejected_status}"} if rejected_status else {}),
            "data": {"series_id": series_id, **metadata, "count": len(capped), "observations": capped,
                     "latest_missing_date": latest_missing_date,
                     "scope": "Current published vintage; dates denote observation periods.",
                     "date_basis": "Observation period; current published vintage, subject to revisions. "
                                   "Historical release dates are not supplied."},
        }, ensure_ascii=False)


def _csv_observations(series_id: str, start: str | None, end: str | None, http_options: dict) -> list[dict] | None:
    params = {"id": series_id}
    if start:
        params["cosd"] = start
    if end:
        params["coed"] = end
    response = throttled_get(_CSV_URL, params=params, **http_options)
    response.raise_for_status()
    rows = csv.DictReader(StringIO(response.text.lstrip("\ufeff")))
    if rows.fieldnames not in (["observation_date", series_id], ["DATE", series_id]):
        return None
    date_key = rows.fieldnames[0]
    return [
        record for row in rows
        if (record := _normalize_observation({"date": row.get(date_key), "value": row.get(series_id)}))
    ]


def _series_metadata(page_url: str, http_options: dict) -> dict:
    """The public series page identifies units and frequency absent from graph CSV."""
    metadata = dict.fromkeys(("title", "unit", "frequency", "series_updated_at"))
    try:
        response = throttled_get(page_url, **http_options)
        response.raise_for_status()
        page = response.text
    except Exception:
        return metadata
    canonical = re.search(r'<meta property="og:url" content="([^"]+)"', page)
    if not canonical or unescape(canonical[1]) != page_url:
        return metadata
    patterns = {
        "title": r'<meta property="og:title" content="([^"]+)"',
        "unit": r'class="series-meta-value-units">\s*([^<]+?)\s*</span>',
        "frequency": r'class="series-meta-value-frequency">\s*([^<]+?)\s*</span>',
        "series_updated_at": r'Updated:\s*<span title="([^"]+)"',
    }
    for field, pattern in patterns.items():
        match = re.search(pattern, page)
        if match:
            metadata[field] = unescape(match[1].strip())
    return metadata


def _parse_observations(payload: Any) -> list[dict]:
    """Extract dated observations from a FRED observations payload.

    Args:
        payload: Decoded FRED JSON; rows live under the ``observations`` array,
            each a ``{date, value}`` record where ``value`` is a string and a
            lone ``"."`` marks a missing reading.

    Returns:
        A list of ``{date, value}`` dicts in served (oldest-first) order, with
        ``value`` coerced to ``float`` or ``None`` for gaps. Empty when the
        payload carries no usable rows.
    """
    if not isinstance(payload, dict):
        return []
    rows = payload.get("observations")
    if not isinstance(rows, list):
        return []

    out: list[dict] = []
    for row in rows:
        record = _normalize_observation(row)
        if record is not None:
            out.append(record)
    return out


def _normalize_observation(row: Any) -> dict | None:
    """Map one raw FRED observation row to our record, or ``None`` if unusable.

    A row with no date carries no anchor and is dropped; a single bad row never
    aborts the batch.

    Args:
        row: One element of the FRED ``observations`` array.

    Returns:
        ``{"date": str, "value": float | None}`` or ``None``.
    """
    if not isinstance(row, dict):
        return None
    date = _clean_date(row.get("date"))
    if date is None:
        return None
    return {"date": date, "value": _to_number(row.get("value"))}


def _clamp_limit(value: Any) -> int:
    """Coerce a requested observation count into the supported range."""
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return _DEFAULT_LIMIT
    return max(1, min(n, _MAX_LIMIT))


def _clean_date(value: Any) -> str | None:
    """Trim a date cell to its ``YYYY-MM-DD`` form, or ``None`` when absent/blank."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        return None


def _to_number(value: Any) -> float | None:
    """Coerce a FRED value cell to ``float``, or ``None`` for gaps / non-numerics.

    FRED encodes a missing reading as the string ``"."``; that and any other
    non-numeric cell map to ``None`` so downstream consumers see an explicit gap.
    """
    if value is None or isinstance(value, bool) or value == "" or value == _MISSING_VALUE:
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _error(message: str) -> str:
    """Render a failure envelope as a JSON string."""
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)
