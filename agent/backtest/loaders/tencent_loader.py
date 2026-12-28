"""Tencent Finance loader: free, no-auth A-share / HK data via HTTP API.

Uses Tencent's ifzq.gtimg.cn API which is not blocked by eastmoney's CDN.
Covers: A-shares (SH/SZ) and HK equities.  No API token required.

API format:
  https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh601595,day,2026-06-01,2026-06-13,500,qfq
  https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=hk00700,day,2026-06-01,2026-06-13,500,qfq
"""

from __future__ import annotations

import json
import logging
import time
from typing import Dict, List, Optional
import ssl
import urllib.request

import certifi
import pandas as pd

from backtest.loaders.additive_conversion import _fetch_equity_bars
from backtest.loaders.base import wants_raw
from backtest.loaders.base import cached_loader_fetch, validate_date_range
from backtest.loaders.registry import register

logger = logging.getLogger(__name__)

_BASE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
_RAW_BASE_URL = "https://web.ifzq.gtimg.cn/appstock/app/kline/kline"

# Tencent fqkline caps a single response at `_PAGE_SIZE` bars.  Requests for a
# multi-year window (e.g. 2018-2025 daily) silently truncate at 500 bars
# (roughly the first 2 years) unless we paginate by advancing the start date.
_CACHE_REVISION = "iso-pagination-v1"
_PAGE_SIZE = 500
# 12 pages * 500 bars = 6000 bars ≈ 24 trading years; a hard cap also guards
# against pathological loop behavior if the API ever stops advancing.
_MAX_PAGES = 12
_PAGE_RETRIES = 3
_PAGE_BACKOFF = 0.6

_SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())

def _is_a_share(code: str) -> bool:
    return code.upper().endswith((".SZ", ".SH"))


def _is_hk_equity(code: str) -> bool:
    return code.upper().endswith(".HK")


@register
class DataLoader:
    """Tencent Finance A-share / HK OHLCV loader (free, HTTP, no auth)."""

    name = "tencent"
    markets = {"a_share", "hk_equity"}
    # Volume unit is market-dependent (HKUDS/Vibe-Trading#1062): the A-share
    # endpoint reports board lots (1 lot = 100 shares) while the HK endpoint
    # reports single shares. Empirically verified 2026-08-11 against
    # 600519.SH (55,128 lots) and 00700.HK (31,100,240 shares).
    volume_units = {"a_share": "lots", "hk_equity": "shares"}
    requires_auth = False

    def is_available(self) -> bool:
        """Always available — uses plain HTTP."""
        return True

    def __init__(self) -> None:
        pass

    raw_markets = frozenset({"a_share"})

    def fetch(
        self,
        codes: List[str],
        start_date: str,
        end_date: str,
        *,
        interval: str = "1D",
        fields: Optional[List[str]] = None,
        adjustment: Optional[str] = None,
    ) -> Dict[str, pd.DataFrame]:
        """Fetch daily bars, forward-adjusted by default.

        Args:
            codes: A-share (``600519.SH``) or HK (``00700.HK``) symbols.
            start_date: Inclusive ``YYYY-MM-DD`` start.
            end_date: Inclusive ``YYYY-MM-DD`` end.
            interval: Daily only; any other interval returns ``{}``.
            fields: Ignored.
            adjustment: ``"raw"`` serves the unadjusted kline/kline series for
                A-shares (stamped ``raw``) and refuses any other symbol;
                ``None`` keeps the qfq series and its #1541 conversion.

        Returns:
            Mapping symbol -> OHLCV DataFrame.

        Raises:
            ValueError: Malformed dates or an unsupported ``adjustment``.
        """
        self.fetch_errors = {}
        validate_date_range(start_date, end_date)
        del fields
        raw = wants_raw(adjustment)

        if interval.strip().lower() not in {"1d", "d", "day", "daily"}:
            self.fetch_errors = dict.fromkeys(codes, "unsupported_interval")
            logger.warning(
                "tencent supports daily bars only; rejecting interval=%s",
                interval,
            )
            return {}

        self.fetch_errors = {}
        return _fetch_equity_bars(
            codes, start_date, end_date, interval, source=self.name, errors=self.fetch_errors,
            raw=raw, is_a_share=_is_a_share, cache=cached_loader_fetch,
            adjusted_fetch=lambda code: self._fetch_one(code, start_date, end_date),
            raw_fetch=lambda code: self._fetch_one(code, start_date, end_date, forward_adjusted=False),
            revision=lambda code: _CACHE_REVISION,
        )

    def _request_page(
        self, code: str, start_date: str, end_date: str, forward_adjusted: bool = True,
    ) -> Optional[pd.DataFrame]:
        """Fetch up to `_PAGE_SIZE` bars in [start_date, end_date]."""
        if not _is_a_share(code) and not _is_hk_equity(code):
            return None

        parts = code.upper().split(".")
        symbol = parts[0]
        suffix = parts[1] if len(parts) > 1 else ""

        if suffix == "SH":
            tencent_code = f"sh{symbol}"
        elif suffix == "SZ":
            tencent_code = f"sz{symbol}"
        elif suffix == "HK":
            # Tencent expects a zero-padded 5-digit HK code (hk00700).
            tencent_code = f"hk{symbol.zfill(5)}"
        else:
            return None

        url = (
            f"{_BASE_URL if forward_adjusted else _RAW_BASE_URL}?param={tencent_code},day,"
            f"{start_date},{end_date},{_PAGE_SIZE}"
            f"{',qfq' if forward_adjusted else ''}"
        )

        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://web.ifzq.gtimg.cn/",
        })
        with urllib.request.urlopen(req, timeout=15, context=_SSL_CONTEXT) as resp:
            raw = resp.read().decode("utf-8")

        data = json.loads(raw)
        if data.get("code") not in (0, None) and not data.get("data"):
            raise ValueError(f"tencent kline error reply: code={data.get('code')}")
        # Response: {"code":0,"data":{"sh601595":{"day":[["2026-06-01","21.32",...], ...]}}}
        stock_data = data.get("data", {})
        if not stock_data:
            return None

        stock_key = tencent_code
        if stock_key not in stock_data:
            raise ValueError("Tencent returned a different symbol")

        # The raw path never borrows qfq bars if the raw series is absent.
        klines = (
            stock_data[stock_key].get("qfqday") or stock_data[stock_key].get("day")
            if forward_adjusted else stock_data[stock_key].get("day")
        )
        if not klines:
            return None

        # Each row: ["date", "open", "close", "high", "low", "volume"]
        rows = []
        for k in klines:
            if len(k) >= 6:
                rows.append({
                    "trade_date": k[0],
                    "open": float(k[1]),
                    "close": float(k[2]),
                    "high": float(k[3]),
                    "low": float(k[4]),
                    "volume": float(k[5]),
                })

        if not rows:
            return None

        df = pd.DataFrame(rows)
        df["trade_date"] = pd.to_datetime(df["trade_date"])
        df = df.set_index("trade_date").sort_index()
        df = df[["open", "high", "low", "close", "volume"]].dropna(
            subset=["open", "high", "low", "close"]
        )
        return df

    def _fetch_one(
        self, code: str, start_date: str, end_date: str, forward_adjusted: bool = True,
    ) -> Optional[pd.DataFrame]:
        """Paginate [start_date, end_date] in `_PAGE_SIZE`-bar windows.

        The Tencent API returns at most 500 bars per request regardless of the
        requested window, so a multi-year range is silently truncated unless we
        advance the start date by one day past the last bar of each page. A
        window this loader cannot serve in full raises instead of returning a
        quietly short series, matching the other bounded-window loaders.
        """
        chunks: List[pd.DataFrame] = []
        # Preserve the research-loader path. The new raw execution endpoint
        # serves its last N bars, so only that path walks backward from end.
        cursor = start_date if forward_adjusted else end_date
        seen_starts: set[str] = set()

        for _ in range(_MAX_PAGES):
            if cursor in seen_starts:
                raise ValueError(
                    f"incomplete tencent history: {code} stopped advancing at "
                    f"{cursor} before reaching {end_date}"
                )
            seen_starts.add(cursor)

            page: Optional[pd.DataFrame] = None
            last_error: Optional[Exception] = None
            for attempt in range(_PAGE_RETRIES):
                try:
                    page = (
                        self._request_page(code, cursor, end_date)
                        if forward_adjusted
                        else self._request_page(code, start_date, cursor, forward_adjusted=False)
                    )
                    last_error = None
                    break
                except Exception as exc:  # noqa: BLE001 - transient network jitter
                    last_error = exc
                    if attempt < _PAGE_RETRIES - 1:
                        time.sleep(_PAGE_BACKOFF * (2 ** attempt))
            if last_error is not None:
                # Partial pages already collected would read as a complete
                # history downstream; a failed page is an error, not a series.
                raise ValueError(
                    f"incomplete tencent history: {code} page at {cursor} failed "
                    f"after {_PAGE_RETRIES} attempts: {last_error}"
                ) from last_error

            if page is None or page.empty:
                break
            chunks.append(page)

            # A short page means the window is exhausted.
            if len(page) < _PAGE_SIZE:
                break
            if forward_adjusted:
                last = page.index.max()
                next_start = (last + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
                if next_start > end_date:
                    break
                cursor = next_start
            else:
                oldest = page.index.min()
                previous_end = (oldest - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
                if previous_end < start_date:
                    break
                cursor = previous_end
        else:
            raise ValueError(
                f"incomplete tencent history: {code} hit {_MAX_PAGES} pages "
                f"without reaching {end_date}"
            )

        if not chunks:
            return None
        df = pd.concat(chunks)
        df = df[~df.index.duplicated(keep="last")].sort_index()
        if not forward_adjusted:
            df = df.loc[start_date:end_date]
            df.attrs["adjustment"] = "raw"
        return df
