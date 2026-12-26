"""Shared read-only HiThink REST transport, with a fixed credential destination."""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import requests

from backtest.loaders._http import throttled_get
from src.config.accessor import get_env_config

_ORIGIN = "https://fuyao.aicubes.cn"
_PATH = re.compile(r"/api/(?:[a-z0-9-]+/)*[a-z0-9-]+")
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_ERRORS = {
    "missing_key": "Configure the HiThink Finance API key in Settings → Market data.",
    "invalid_key": "HiThink rejected the API key. Check the credential and account permissions.",
    "forbidden": "HiThink has not granted this account access to the requested data.",
    "invalid_request": "HiThink rejected the query parameters.",
    "unknown_symbol": "HiThink could not identify the requested instrument or record.",
    "no_data": "HiThink has no data available for this request.",
    "rate_limited": "HiThink request limit reached. Retry later.",
    "unavailable": "HiThink is unavailable or returned an invalid response.",
}
_BUSINESS_ERRORS = {
    1001: "invalid_request", 1002: "invalid_request", 1003: "invalid_request", 1004: "invalid_request",
    2001: "invalid_key", 2003: "invalid_key", 2004: "forbidden",
    3001: "unknown_symbol", 3002: "no_data", 3004: "invalid_request", 4001: "rate_limited",
}


class HithinkError(Exception):
    """Only application-owned error text may reach the model or a log."""

    def __init__(self, code: str = "unavailable") -> None:
        self.code = code if code in _ERRORS else "unavailable"
        super().__init__(_ERRORS[self.code])


def _configured_key() -> str:
    return (get_env_config().data.hithink_finance_api_key or "").strip()


def is_configured() -> bool:
    return bool(_configured_key())


def stock_code(value: str) -> str:
    """Normalize A-share stock codes; never change the requested exchange."""
    from src.instrument_query import qualified_symbol

    raw = str(value).strip().upper()
    symbol = qualified_symbol(raw) or raw
    match = re.fullmatch(r"([0-9]{6})(?:\.(SH|SZ|BJ))?", symbol)
    if match:
        ticker, supplied = match.groups()
        if ticker.startswith(("60", "68")):
            exchange = "SH"
        elif ticker.startswith(("00", "30")):
            exchange = "SZ"
        elif ticker.startswith(("4", "8", "92")):
            exchange = "BJ"
        else:
            exchange = None
        if exchange and supplied in (None, exchange):
            return f"{ticker}.{exchange}"
    raise ValueError("Expected an A-share stock code with its listing exchange (SH, SZ or BJ).")


def shanghai_timestamp(value: Any) -> str | None:
    """Provider timestamps are Unix milliseconds. Keep absent timestamps absent."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 1_000_000_000_000:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, _SHANGHAI).isoformat()
    except (OSError, ValueError, OverflowError):
        return None


def get_data(path: str, params: dict[str, Any], *, api_key: str | None = None) -> dict:
    """Fetch one REST page. Credentials never enter URLs, redirects or errors."""
    if not _PATH.fullmatch(path):
        raise HithinkError("invalid_request")
    key = _configured_key() if api_key is None else api_key.strip()
    if not key:
        raise HithinkError("missing_key")
    if not key.isascii() or not key.isprintable() or any(ch.isspace() for ch in key):
        raise HithinkError("invalid_key")

    # A single bounded retry for transient reads; avoid credential retries
    # and allow the caller's existing fallback chain to proceed promptly.
    for attempt in range(2):
        error = "unavailable"
        transient = False
        try:
            response = throttled_get(
                _ORIGIN + path, host_key="hithink", min_interval=0.3,
                params=params, headers={"X-api-key": key, "Accept": "application/json"},
                timeout=8, allow_redirects=False,
            )
            status = response.status_code
            if status == 200:
                body = response.json()
                if not isinstance(body, dict) or type(body.get("code")) is not int:
                    raise HithinkError()
                code = body["code"]
                if code == 0 and isinstance(body.get("data"), dict):
                    return body["data"]
                error = _BUSINESS_ERRORS.get(code, "unavailable")
                transient = code in {4001, 5001, 5002, 5003}
            else:
                error = {401: "invalid_key", 403: "forbidden", 429: "rate_limited"}.get(status, "unavailable")
                transient = status in {429, 500, 502, 503, 504}
        except (requests.Timeout, requests.ConnectionError):
            transient = True
        except (requests.RequestException, ValueError):
            pass
        if attempt or not transient:
            raise HithinkError(error)
        time.sleep(0.8)
    raise HithinkError()


def snapshot(symbol: str, *, api_key: str | None = None) -> dict:
    """Read one stock so the response-level timestamp belongs to that stock."""
    import math

    code = stock_code(symbol)
    data = get_data("/api/a-share/prices/snapshot", {"thscodes": code}, api_key=api_key)
    rows = data.get("item")
    if rows == []:
        raise HithinkError("no_data")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise HithinkError()
    row = rows[0]
    if row.get("thscode") != code or row.get("ticker") not in (None, code[:6]):
        raise HithinkError()
    fields = ("last_price", "open_price", "high_price", "low_price", "prev_price", "price_change",
              "price_change_ratio_pct", "volume", "turnover")
    quote = {key: row.get(key) for key in fields}
    for key, value in quote.items():
        if value is None:
            continue
        if type(value) not in (float, int) or not math.isfinite(value):
            raise HithinkError()
        if key not in {"price_change", "price_change_ratio_pct"} and value < 0:
            raise HithinkError()
    if not quote["last_price"]:
        raise HithinkError("no_data")
    return {"code": code, "as_of": shanghai_timestamp(data.get("timestamp")), "currency": "CNY",
            "volume_unit": "shares", "turnover_unit": "CNY", **quote}
