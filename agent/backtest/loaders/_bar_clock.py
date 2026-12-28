"""Exchange and provider clocks for historical intraday bars.

The upstream v0.1.21 calendar policy is kept here without pulling in the
data gateway or the exchange calendar dependency for simple bar labelling.
"""

from __future__ import annotations

import re


# Only naive labels need the provider timezone. A label with an offset always
# retains its instant. The second field describes the native bar boundary.
_SOURCE_CLOCKS = {
    "yahoo": ("UTC", "bar_open"),
    "yfinance": ("exchange", "bar_open"),
    "eastmoney": ("Asia/Shanghai", "bar_end"),
    "tushare": ("Asia/Shanghai", "bar_end"),
    "baostock": ("Asia/Shanghai", "bar_end"),
    "futu": ("exchange", "bar_end"),
    "india_broker": ("Asia/Kolkata", "bar_open"),
    **{source: ("UTC", "bar_open") for source in (
        "ccxt", "binance", "okx", "nobitex", "wallex", "longbridge", "mt5", "local",
    )},
}


def intraday_source_clock(source: str) -> dict[str, str]:
    """Read a provider's native label convention, rejecting unknown clocks."""
    if source not in _SOURCE_CLOCKS:
        raise ValueError(f"source {source!r} declares no intraday clock")
    timezone, basis = _SOURCE_CLOCKS[source]
    return {"timezone": timezone, "timestamp_basis": basis}


_MARKET_ZONES = {
    "a_share": "Asia/Shanghai", "hk_equity": "Asia/Hong_Kong",
    "us_equity": "America/New_York", "ca_equity": "America/Toronto",
    "india_equity": "Asia/Kolkata", "kr_equity": "Asia/Seoul",
    "uk_equity": "Europe/London", "vietnam_equity": "Asia/Ho_Chi_Minh",
    "crypto": "UTC", "forex": "UTC",
}
_VENUE_ZONES = {
    "SS": "Asia/Shanghai", "T": "Asia/Tokyo", "TW": "Asia/Taipei", "TWO": "Asia/Taipei",
    "BA": "America/Argentina/Buenos_Aires", "SA": "America/Sao_Paulo",
    "DE": "Europe/Berlin", "PA": "Europe/Paris", "AS": "Europe/Amsterdam",
    "MI": "Europe/Rome", "SW": "Europe/Zurich", "WA": "Europe/Warsaw",
    "CME": "America/Chicago", "CBOT": "America/Chicago", "NYMEX": "America/New_York",
    "COMEX": "America/New_York", "EUREX": "Europe/Berlin",
}


def exchange_timezone(code: str, declared: str | None = None) -> str:
    """Return the exchange zone for a listed symbol or its source-declared zone."""
    from backtest.engines._market_hooks import _is_china_futures, matched_market, strip_local_prefix

    symbol = strip_local_prefix(str(code).strip().upper())
    if symbol.endswith(("=F.US", "=X.US")):
        symbol = symbol[:-3]
    # The local engine defaults unknown instruments to A-share rules. Never
    # silently move an unknown index or foreign listing to Shanghai's clock.
    market = matched_market(symbol)
    # Futu and Longbridge accept HK codes without leading zeros (5.HK).
    if re.fullmatch(r"[0-9]{1,5}\.HK", symbol):
        market = "hk_equity"
    if re.fullmatch(r"\d{6}", symbol):
        market = "a_share"
    if re.fullmatch(r"[A-Z0-9]+[-/]?(?:IRT|TMN|USDC|USDT)(?:-PERP)?", symbol):
        market = "crypto"
    if market == "futures" and _is_china_futures(symbol):
        return _MARKET_ZONES["a_share"]
    venue = symbol.rsplit(".", 1)[1] if "." in symbol else None
    zone = _MARKET_ZONES.get(market) or _VENUE_ZONES.get(venue) or declared
    if not zone:
        raise ValueError(f"no exchange timezone is declared for {code}")
    return zone
