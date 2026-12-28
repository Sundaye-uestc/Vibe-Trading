"""HiThink A-share research bars from the official historical-batch API."""

from __future__ import annotations

import logging
from datetime import date, timedelta

import pandas as pd

from backtest.loaders import hithink_client
from backtest.loaders.base import (
    loader_cache_get,
    loader_cache_put,
    resample_bars,
    source_interval,
    validate_date_range,
    validate_ohlc,
)
from backtest.loaders.registry import register

logger = logging.getLogger(__name__)

_HISTORY_PATH = "/api/a-share/prices/historical-batch"
_BATCH_SIZE = 10
# Stay within the endpoint's ten-year window, including leap days and the
# full final trading day. Adjacent slices never share a trading date.
_WINDOW = timedelta(days=3650)
_COLUMNS = {
    "open_price": "open",
    "high_price": "high",
    "low_price": "low",
    "close_price": "close",
    "volume": "volume",
    "turnover": "amount",
}


def _midnight_ms(day: date) -> int:
    return pd.Timestamp(day, tz="Asia/Shanghai").value // 1_000_000


def stock_symbols(codes: list[str]) -> dict[str, str]:
    """Only eligible stock listings from a potentially mixed mainland basket."""
    requested = {}
    for code in codes:
        try:
            requested[code] = hithink_client.stock_code(code)
        except ValueError:
            continue
    return requested


def _daily_frame(rows: list[dict], start: date, end: date) -> pd.DataFrame:
    """Use local exchange dates, preserve CNY, and normalize shares to lots."""
    raw = pd.DataFrame.from_records(rows)
    stamps = pd.to_datetime(raw["date_ms"], unit="ms", utc=True, errors="raise")
    dates = stamps.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None).dt.normalize()
    if dates.isna().any() or dates.duplicated().any():
        raise ValueError("Missing or ambiguous trading date")
    frame = raw.reindex(columns=_COLUMNS).rename(columns=_COLUMNS)
    frame = frame.apply(pd.to_numeric, errors="coerce").astype(float)
    frame.index = pd.DatetimeIndex(dates, name="trade_date")
    frame = frame.sort_index().loc[start.isoformat():end.isoformat()]
    frame = frame.dropna(subset=["open", "high", "low", "close"])
    frame = validate_ohlc(frame)
    for field in ("volume", "amount"):
        # Missing turnover/volume is unknown, never a synthetic zero.
        frame[field] = frame[field].where((frame[field] >= 0) & (frame[field] < float("inf")))
    frame["volume"] /= 100
    frame.attrs["quote_currency"] = "CNY"
    return frame


def _history(codes: list[str], start: date, end: date) -> dict[str, list[dict]]:
    """Collect whole windows per code. A failed page cannot yield partial history."""
    pending: dict[str, list[dict]] = {code: [] for code in codes}
    cursor = start
    stop = end + timedelta(days=1)
    while cursor < stop and pending:
        next_day = min(cursor + _WINDOW, stop)
        data = hithink_client.get_data(_HISTORY_PATH, {
            "thscodes": ",".join(pending),
            "interval": "1d",
            "start": _midnight_ms(cursor),
            "end": _midnight_ms(next_day) - 1,
            "adjust": "forward",
        })
        if (data.get("interval") != "1d" or data.get("adjust") != "forward"
                or not isinstance(data.get("item"), list)):
            raise hithink_client.HithinkError()
        # Empty groups are legitimate before an IPO. Missing groups, in
        # contrast, mean the server could not resolve the requested security.
        seen = set()
        for group in data["item"]:
            if not isinstance(group, dict):
                continue
            code = group.get("thscode")
            if not isinstance(code, str) or code not in pending:
                continue
            rows = group.get("item")
            if code in seen or not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                del pending[code]
                continue
            seen.add(code)
            pending[code].extend(rows)
        for missing in pending.keys() - seen:
            del pending[missing]
        cursor = next_day
    return pending


@register
class DataLoader:
    """Forward-adjusted OHLCV. The shared calendar aggregator handles weeks and months."""

    name = "hithink"
    markets = {"a_share"}
    requires_auth = True
    volume_units = {"a_share": "lots"}

    def is_available(self) -> bool:
        return hithink_client.is_configured()

    def fetch(
        self, codes: list[str], start_date: str, end_date: str,
        *, interval: str = "1D", fields: list[str] | None = None,
    ) -> dict[str, pd.DataFrame]:
        self.fetch_errors: dict[str, str] = {}
        validate_date_range(start_date, end_date)
        if source_interval(interval) != "1D":
            self.fetch_errors = dict.fromkeys(codes, "unsupported_interval")
            return {}
        if not self.is_available():
            self.fetch_errors = dict.fromkeys(codes, "source_unavailable")
            return {}
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        requested = stock_symbols(codes)
        failures: dict[str, str] = {}

        cache = dict(source=self.name, timeframe="1D", start_date=start_date, end_date=end_date, fields=None)
        frames: dict[str, pd.DataFrame] = {}
        missing = []
        for symbol in dict.fromkeys(requested.values()):
            cached = loader_cache_get(symbol=symbol, **cache)
            if cached is not None and not cached.empty:
                frames[symbol] = cached
            else:
                missing.append(symbol)

        for i in range(0, len(missing), _BATCH_SIZE):
            try:
                batch = _history(missing[i:i + _BATCH_SIZE], start, end)
            except hithink_client.HithinkError as exc:
                logger.warning("HiThink history: %s", exc)
                if exc.code in {"unknown_symbol", "no_data", "invalid_request"}:
                    reason = "invalid_data" if exc.code == "invalid_request" else "no_data"
                    failures.update(dict.fromkeys(missing[i:i + _BATCH_SIZE], reason))
                    continue
                failures.update(dict.fromkeys(missing[i:], "source_unavailable"))
                break
            for symbol, rows in batch.items():
                if not rows:
                    continue
                try:
                    frame = _daily_frame(rows, start, end)
                except (KeyError, ValueError, TypeError, OverflowError):
                    failures[symbol] = "invalid_data"
                    logger.warning("HiThink: invalid historical bars for %s", symbol)
                    continue
                if not frame.empty:
                    frames[symbol] = frame
                    loader_cache_put(symbol=symbol, frame=frame, **cache)
        for code in codes:
            if code not in requested:
                self.fetch_errors[code] = "source_unavailable"
            elif requested[code] not in frames:
                self.fetch_errors[code] = failures.get(requested[code], "no_data")
        return {
            code: resample_bars(frames[symbol], interval)
            for code, symbol in requested.items() if symbol in frames
        }
