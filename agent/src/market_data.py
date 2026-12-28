"""Shared market data helpers for MCP and local agent tools."""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable
from typing import Any

import pandas as pd

from backtest.loaders.yahoo_client import is_native_listing
from src.market_observations import RECOVERY

logger = logging.getLogger(__name__)

DEFAULT_MAX_ROWS = 250
RAW_ADJUSTMENT = "raw"

# Use the backtest market classifier for established venues. Provider-native
# spellings (e.g. a Yahoo continuous future or an IRT crypto pair) can
# select a more specific source than the broad asset class.
_MARKET_QUOTE_SOURCES = {
    "us_equity": "yahoo", "ca_equity": "yahoo", "uk_equity": "yahoo",
    "india_equity": "yahoo", "vietnam_equity": "yahoo", "index": "yahoo",
    "hk_equity": "tencent", "kr_equity": "pykrx", "forex": "mt5",
    "futures": "akshare", "crypto": "okx",
}


def detect_source(code: str) -> str | None:
    """Infer the preferred quote source without translating an unknown venue."""
    from backtest.engines._market_hooks import _detect_market

    upper = code.strip().upper()
    if upper.startswith("LOCAL:"):
        return "local"
    if re.fullmatch(r"[A-Z]+[-/]?IRT", upper):
        return "nobitex"
    if re.fullmatch(r"[A-Z]+[-/]?TMN", upper):
        return "wallex"
    if upper.endswith("/USDT"):
        return "ccxt"
    if re.fullmatch(r"[A-Z0-9]+=[FX](?:\.US)?", upper) or upper.startswith("^"):
        return "yahoo"
    if re.fullmatch(r"[A-Z]+-USD", upper):
        return "yfinance"
    market = _detect_market(upper)
    if market in _MARKET_QUOTE_SOURCES:
        return _MARKET_QUOTE_SOURCES[market]
    if re.fullmatch(r"\d{6}\.(?:SZ|SH|BJ)", upper):
        return "tencent"
    if is_native_listing(upper):
        return "yahoo"
    if re.fullmatch(r"(?:SH|SZ|BJ)?\d{6}(?:\.(?:OF|IB))?", upper):
        return "tushare"
    # Free text / opaque identifiers require a symbol lookup. They are not
    # evidence of a mainland listing merely because every pattern missed.
    return None


_SOURCE_PATTERNS = [
    (re.compile(r"^[A-Z0-9]{4}\.T$", re.I), "yahoo"),
    (re.compile(r"^local:", re.I), "local"),
    (re.compile(r"^\d{6}\.(SZ|SH|BJ)$", re.I), "tencent"),
    (re.compile(r"^[A-Z0-9&.\-]+\.US$", re.I), "yahoo"),
    (re.compile(r"^\d{3,5}\.HK$", re.I), "tencent"),
    # India: NSE (RELIANCE.NS) / BSE (500325.BO). Tickers may carry '&' and '-'
    # (e.g. M&M.NS, BAJAJ-AUTO.NS). Served by Yahoo's public chart endpoint.
    (re.compile(r"^[A-Z0-9&.\-]+\.(NS|BO)$", re.I), "yahoo"),
    # Canada: Toronto Stock Exchange (TD.TO) / TSX Venture (PNG.V).
    (re.compile(r"^[A-Z0-9&.\-]+\.(TO|V)$", re.I), "yahoo"),
    # Argentina: BYMA equities and CEDEARs use Yahoo's canonical .BA suffix.
    (re.compile(r"^[A-Z0-9&.\-]+\.BA$", re.I), "yahoo"),
    # Brazil: B3 equities, FIIs, ETFs and BDRs use Yahoo's canonical .SA suffix.
    (re.compile(r"^[A-Z0-9]+\.SA$", re.I), "yahoo"),
    # UK: London Stock Exchange (VOD.L, SHEL.L). Yahoo serves the suffix
    # verbatim; without this they fell through to the tushare default and were
    # routed to China-market loaders that cannot resolve them.
    (re.compile(r"^[A-Z0-9&.\-]+\.L$", re.I), "yahoo"),
    # Taiwan: TWSE (2330.TW) / TPEx (6488.TWO). Yahoo serves both suffixes
    # verbatim; without this they fell through to the tushare default and were
    # routed to China-market loaders that cannot resolve them.
    (re.compile(r"^[A-Z0-9]+\.TWO?$", re.I), "yahoo"),
    # Yahoo futures (GC=F, CL=F) and forex (EURUSD=X) suffix conventions —
    # served verbatim by Yahoo's public chart endpoint (#718). Without these,
    # such symbols fell through to the ``tushare`` default and were routed to
    # China-market loaders that cannot resolve them.
    (re.compile(r"^[A-Z0-9]+=F$", re.I), "yahoo"),
    (re.compile(r"^[A-Z]+=X$", re.I), "yahoo"),
    # Yahoo index symbols (^SPX, ^GSPC, ^FTSE, ^VIX, ...) — served verbatim,
    # same convention as =F/=X. Without this they fell to the tushare default.
    (re.compile(r"^\^[A-Za-z0-9.\-]+$", re.I), "yahoo"),
    # Korea: KOSPI (005930.KS) / KOSDAQ (247540.KQ), 6-digit codes. Served by
    # pykrx (KRX public data, no auth); registry falls back to Yahoo/yfinance.
    (re.compile(r"^\d{6}\.(KS|KQ)$", re.I), "pykrx"),
    (re.compile(r"^(?=[A-Z0-9]*[A-Z])[A-Z0-9]+-USDT$", re.I), "okx"),
    (re.compile(r"^(?=[A-Z0-9]*[A-Z])[A-Z0-9]+/USDT$", re.I), "ccxt"),
    # Iran: Nobitex IRT-quoted crypto pairs (BTCIRT / BTC-IRT). Toman-
    # denominated public UDF endpoint, no auth; explicit-source only (not in
    # the crypto fallback chain — non-IRT pairs would never resolve there).
    (re.compile(r"^[A-Z]+[-/]?IRT$", re.I), "nobitex"),
    # Iran: Wallex TMN-quoted crypto pairs (USDTTMN / USDT-TMN). Public UDF
    # endpoint, no auth; explicit-source only like nobitex.
    (re.compile(r"^[A-Z]+[-/]?TMN$", re.I), "wallex"),
    # Forex pairs and metals (EUR/USD, XAU/USD, EURUSD.FX). mt5 is the head of
    # the forex chain and degrades to akshare/yfinance via the registry when no
    # local MT5 terminal is attached. The 3-letter quote cannot collide with
    # the 4-letter /USDT crypto rule above.
    (re.compile(r"^[A-Z]{3}/[A-Z]{3}$", re.I), "mt5"),
    (re.compile(r"^[A-Z]{6}\.FX$", re.I), "mt5"),
]


def data_market(code: str) -> str:
    """Resolve a data identity without the legacy backtest A-share default.

    Raises:
        ValueError: No public market rule recognizes the symbol.
    """
    from backtest.engines._market_hooks import _detect_market, matched_market

    clean = code.strip().upper()
    if clean.startswith("LOCAL:"):
        return _detect_market(clean)
    market = matched_market(clean)
    if market is not None:
        return market
    if re.fullmatch(r"\d{6}(?:\.SS)?", clean):
        return "a_share"
    if re.fullmatch(r"[A-Z]+[-/]?(?:IRT|TMN)", clean):
        return "crypto"
    if is_native_listing(clean) or clean.startswith("^") or re.fullmatch(r"[A-Z0-9]+=[FX]", clean):
        return "global_listing"
    raise ValueError(f"Unsupported market identity: {code}. Use search_symbol to resolve a supported venue.")


def normalize_crypto_symbol(code: str) -> str:
    """Normalize USDT spot aliases without changing the requested quote asset."""
    cleaned = code.strip().upper()
    match = re.fullmatch(r"((?!\d+[-/]?USDT)[A-Z0-9]{2,})[-/]?USDT", cleaned)
    return f"{match.group(1)}-USDT" if match else code


def get_loader(source: str):
    """Resolve one candidate exactly; the caller owns the per-symbol fallback order."""
    from backtest.loaders.registry import get_loader_cls_with_fallback

    return get_loader_cls_with_fallback(source, exact_only=True)


#: ISO-4217-style fiat codes. A pair whose BOTH legs are fiat is an FX pair,
#: never a crypto instrument — ``GBP/USD`` used to be classified as the crypto
#: pair "GBP-USD" (its quote leg USD is a crypto-connector quote asset) by the
#: symbol-search tool's pair classifier and by the grounding ledger's symbol
#: scanner, which then disagreed with the search result ("GBPUSD=X") and made
#: the identity gate flag a conflict. One canonicalization is shared here so
#: search, fetch and grounding all agree.
FIAT_CODES = frozenset(
    {
        "USD", "EUR", "GBP", "JPY", "CHF", "CNY", "CNH", "HKD", "AUD", "NZD",
        "CAD", "KRW", "INR", "SGD", "SEK", "NOK", "DKK", "MXN", "BRL", "ZAR",
        "TRY", "RUB", "PLN", "THB", "MYR", "IDR", "PHP", "VND", "ILS", "AED",
        "SAR", "EGP", "CZK", "HUF", "RON", "CLP", "COP", "PEN", "TWD", "CUP",
    }
)

#: Yahoo-served FX pair symbol forms, canonicalized to ``XXXYYY=X``.
_FX_PAIR_RE = re.compile(r"^(?P<base>[A-Z]{3})(?:/)?(?P<quote>[A-Z]{3})$", re.IGNORECASE)


def canonical_fx_pair(value: str) -> str | None:
    """Return a Yahoo FX pair in canonical ``XXXYYY=X`` form, or ``None``.

    Recognizes ``GBP/USD``, ``GBPUSD`` and ``GBPUSD=X`` (both legs must be
    fiat codes — ``ETH/USD`` and ``XAU/USD`` are not FX pairs) and returns
    the canonical spelling the market-data fetch layer serves directly.
    """
    clean = str(value or "").strip().upper()
    if clean.endswith("=X"):
        clean = clean[:-2]
    matched = _FX_PAIR_RE.fullmatch(clean)
    if not matched:
        return None
    base, quote = matched.group("base"), matched.group("quote")
    if base not in FIAT_CODES or quote not in FIAT_CODES:
        return None
    return f"{base}{quote}=X"


# Canadian venue-alias helper: TSX (.TO) <-> TSX Venture (.V).
#
# A Canadian issuer lists on exactly one of the two venues. When a listing
# moves (graduation TSX-V -> TSX, or the rarer reverse), Yahoo keeps only the
# current venue's symbol; the old one 404s (HIVE.V -> HIVE.TO after HIVE
# Digital Technologies graduated to the main board). ``fetch_market_data``
# uses this to retry the sibling suffix before recording a symbol as
# ``_unresolved``, so moved listings resolve without a manual yfinance detour.
_CA_SUFFIX_RE = re.compile(r"^(?P<base>[A-Z0-9&.\-]+)\.(?P<suffix>TO|V)$", re.I)


def _ca_venue_sibling(code: str) -> str | None:
    """Return the other Canadian venue's symbol for a ``.TO``/``.V`` code.

    ``HIVE.V`` -> ``HIVE.TO``, ``TD.TO`` -> ``TD.V``, ``BBD-B.TO`` ->
    ``BBD-B.V`` (hyphenated class base preserved). Returns ``None`` for any
    symbol that is not a Canadian ``.TO``/``.V`` ticker, so non-Canadian
    lookups are never touched by the venue fallback.
    """
    match = _CA_SUFFIX_RE.match(code.strip())
    if not match:
        return None
    sibling = "V" if match.group("suffix").upper() == "TO" else "TO"
    return f"{match.group('base')}.{sibling}"


def cap_rows(records: list, max_rows: int) -> list | dict[str, object]:
    """Bound a per-symbol row list to keep tool payloads within budget."""
    n = len(records)
    if max_rows < 0:
        max_rows = DEFAULT_MAX_ROWS
    if max_rows == 0 or n <= max_rows:
        return records
    step = math.ceil(n / max_rows)
    sampled = records[::step]
    if sampled[-1] is not records[-1]:
        sampled = sampled + [records[-1]]
    return {
        "rows": n,
        "returned": len(sampled),
        "truncated": True,
        "policy": f"every-{step}th-row (even stride; last bar pinned)",
        "hint": "narrow the date range, coarsen interval, or set max_rows=0 for all rows",
        "data": sampled,
        # Striding may skip the previous close. Preserve the actual ending
        # pair separately so a sampled move cannot pass as a one-bar return.
        "last_rows": records[-2:],
    }


def _json_safe(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _check_adjustment(adjustment: str | None) -> None:
    """Refuse an adjustment request the fetch path does not implement.

    Args:
        adjustment: ``None`` for each source's default caliber, or ``"raw"``.

    Raises:
        ValueError: Any other value.
    """
    if adjustment not in (None, RAW_ADJUSTMENT):
        raise ValueError(f"adjustment must be omitted or {RAW_ADJUSTMENT!r}; got {adjustment!r}")


def _raw_route(loader_cls: type, source: str, market: str, symbol: str) -> str | None:
    """Say how a loader can serve unadjusted bars for one symbol.

    Args:
        loader_cls: The resolved loader class.
        source: The source name that loader serves under.
        market: The symbol's market.
        symbol: The requested symbol.

    Returns:
        ``"request"`` when the loader declares the market in ``raw_markets``
        and so honours ``fetch(..., adjustment="raw")``; ``"native"`` when its
        default series is already unadjusted there (an index, a raw source);
        ``None`` when it cannot serve raw bars and must be skipped.
    """
    from backtest.loaders.registry import price_caliber

    if market in getattr(loader_cls, "raw_markets", ()):
        return "request"
    if price_caliber(source, market, symbol) in _UNADJUSTED_CALIBERS:
        return "native"
    return None


def _fetch_market_data_direct(
    *,
    codes: list[str],
    start_date: str,
    end_date: str,
    source: str = "auto",
    interval: str = "1D",
    max_rows: int = DEFAULT_MAX_ROWS,
    loader_resolver: Callable[[str], type] = get_loader,
    fallback_chain_provider: Callable[[str], list[str]] | None = None,
    max_fallback_attempts: int = 5,
    include_provenance: bool = False,
    include_diagnostics: bool = True,
    adjustment: str | None = None,
    as_frames: bool = False,
) -> dict[str, Any]:
    """Fetch normalized OHLCV data through the repository loader layer.

    When ``source="auto"`` (or any resolved source), if the chosen loader
    raises during :meth:`fetch` the call falls through to the next source in
    the market's :data:`backtest.loaders.registry.FALLBACK_CHAINS` (e.g. crypto
    OKX → Binance → CCXT → Yahoo). At most ``max_fallback_attempts`` retries
    are attempted before the symbol is recorded as ``_unresolved``.

    With ``include_diagnostics=True`` unresolved symbols also carry per-source
    reasons and recovery hints. Tool calls enable this by default.

    With ``include_provenance=True`` each symbol carries ``_provenance``
    metadata including ``volume_unit`` — the unit of the ``volume`` column as
    declared by the serving loader for that market (``"lots"`` = board lots of
    100 shares, ``"shares"`` = single shares, ``None`` = undeclared). Volume
    units are source- and market-dependent (HKUDS/Vibe-Trading#1062), so
    consumers must read this field instead of assuming a unit.
    """
    from backtest.engines._market_hooks import _detect_market
    from backtest.loaders.base import (
        NoAvailableSourceError, acquisition_error_kind, is_intraday_interval,
        resample_bars, source_interval,
    )
    from backtest.loaders.registry import (
        FALLBACK_CHAINS,
        _NO_NETWORK_FALLBACK_SOURCES,
        get_source_order_override,
        frame_caliber,
        refresh_source_order_overrides,
    )

    from src.data_gateway.reads import managed_reader

    # Pick up MARKET_DATA_ORDER_* overrides that appeared after this module's
    # import (e.g. ~/.vibe-trading/.env loaded lazily, or a Settings PUT in
    # another code path). Snapshot-gated: no-op when nothing changed.
    _check_adjustment(adjustment)
    refresh_source_order_overrides()

    results: dict[str, Any] = {}
    failures: dict[str, list[dict[str, str]]] = {}

    def record(symbol: str, candidate: str, reason: str) -> None:
        if not isinstance(reason, str) or reason not in RECOVERY:
            reason = "fetch_failed"
        failures.setdefault(symbol, []).append({"source": candidate, "reason": reason})

    provenance: dict[str, dict[str, Any]] = {}
    result_aliases = {
        code: code.split(":", 1)[1]
        if code.lower().startswith("local:")
        else code
        for code in codes
    }

    groups: dict[tuple[str, str], list[str]] = {}
    for code in codes:
        src = detect_source(code) if source == "auto" else source
        if src is None:
            continue
        market = _detect_market(code.upper())
        if market == "a_share" and is_native_listing(code):
            # The engine dispatcher's legacy default is A-shares. A previously
            # unseen venue is a quote lookup, not evidence of CNY settlement.
            market = "global_listing"
        groups.setdefault((src, market), []).append(code)

    def _chain_for(src: str, market: str) -> list[str]:
        """Return the ordered fallback chain for ``src``.

        Prefers the chain of the symbol's own market when ``src`` is a member
        of it. Matching by source name alone is ambiguous — ``yahoo`` appears
        in the US, HK, India and Korea chains, and a first-match lookup would
        send HK symbols down the US chain, exhausting the attempt budget on
        US-only sources.

        Falls back to ``[src]`` so an explicit source outside any chain still
        gets at least one attempt.
        """
        if fallback_chain_provider is not None:
            return fallback_chain_provider(src)
        if src in {"yahoo", "yfinance"} and market in {"global_listing", "futures", "forex"}:
            # Both adapters preserve the requested spelling. US equity loaders
            # in unrelated chains may strip the suffix and serve a namesake.
            return ["yahoo", "yfinance"]
        market_chain = FALLBACK_CHAINS.get(market, [])
        if src in market_chain or (market == "a_share" and src == "yahoo"):
            return market_chain
        for chain in FALLBACK_CHAINS.values():
            if src in chain:
                return chain
        return [src]

    def _fetch_via_chain(
        src: str, market: str, src_codes: list[str]
    ) -> tuple[dict[str, Any], str | None, type | None, dict[str, tuple[str, type]]]:
        """Run the ordered source chain for one group, per symbol.

        Returns ``(data_map, used_source, provider_cls, symbol_sources)`` —
        ``data_map`` keyed by requested symbol -> OHLCV frame (possibly
        empty), ``used_source``/``provider_cls`` the first source that served
        anything (``None`` when every attempt failed), and ``symbol_sources``
        mapping each served symbol to the source that actually served it. A
        partially successful attempt no longer stops the walk: symbols the
        loader omitted are retried down the chain and merged in.
        """
        chain = _chain_for(src, market)
        # An env-configured order override (MARKET_DATA_ORDER_<MARKET>, set
        # via the Settings page) rewrites the attempt order for auto-detected
        # sources: the override list IS the attempt order, so a user who put
        # tushare first actually starts there. Guards: explicit source
        # requests stay src-first; the fallback_chain_provider test hook wins;
        # local:/qveris/tickerall/fmp keep their no-network entry point
        # (explicit fmp must not silently return yahoo on Stable 403 — issue #1270).
        # Sources in _NO_NETWORK_FALLBACK_SOURCES never walk the chain.
        if src in _NO_NETWORK_FALLBACK_SOURCES:
            candidates = [src]
            override = None
        else:
            override = (
                get_source_order_override(market)
                if source == "auto"
                and fallback_chain_provider is None
                else None
            )
            candidates = (
                list(override)
                if override is not None and src in override
                else [src, *chain]
            )
        if (source == "auto" and market == "a_share" and is_intraday_interval(interval)
                and fallback_chain_provider is None and not override and src == "tencent"):
            # The native daily sources do not serve intraday bars. Preserve
            # domestic source preference and keep the last slot for Yahoo.
            daily_only = {"tencent", "hithink", "baostock", "akshare"}
            candidates = [s for s in candidates if s not in daily_only and s != "local"]
            candidates.extend(["yahoo", "local"])
        data_map: dict[str, Any] = {}
        symbol_sources: dict[str, tuple[str, type]] = {}
        used_source: str | None = None
        provider_cls: type | None = None
        remaining = list(dict.fromkeys(src_codes))
        attempted_providers: set[str] = set()
        budget = max(1, max_fallback_attempts)
        for attempt_src in dict.fromkeys(candidates):
            if not remaining or not budget:
                break
            if attempt_src == "hithink" and src != attempt_src and fallback_chain_provider is None:
                # Unconfigured credentials and unsupported instruments (e.g.
                # all remaining symbols are ETFs) must not displace a fallback.
                from backtest.loaders.hithink_client import is_configured
                from backtest.loaders.hithink_loader import stock_symbols

                if source_interval(interval) != "1D" or not is_configured() or not stock_symbols(remaining):
                    continue
            budget -= 1
            try:
                loader_cls = loader_resolver(attempt_src)
            except NoAvailableSourceError:
                for symbol in remaining:
                    record(symbol, attempt_src, "source_unavailable")
                logger.debug("loader %r unavailable", attempt_src)
                continue
            except Exception as exc:  # noqa: BLE001 — resolver may raise for non-network reasons
                for symbol in remaining:
                    record(symbol, attempt_src, "source_unavailable")
                logger.debug("loader %r resolver failed: %s", attempt_src, type(exc).__name__)
                continue
            # A resolver can substitute a provider. Attribute the frame to
            # the provider that actually served it and only try it once.
            declared = getattr(loader_cls, "name", None)
            serving_source = declared if isinstance(declared, str) and declared.strip() else attempt_src
            if serving_source in attempted_providers:
                budget += 1
                continue
            attempted_providers.add(serving_source)
            eligible = remaining
            options: dict[str, str] = {}
            if adjustment is not None:
                routes = {symbol: _raw_route(loader_cls, serving_source, market, symbol) for symbol in remaining}
                eligible = [symbol for symbol in remaining if routes[symbol] is not None]
                for symbol, route in routes.items():
                    if route is None:
                        record(symbol, serving_source, "adjustment_unsupported")
                if not eligible:
                    continue
                if "request" in routes.values():
                    options["adjustment"] = adjustment
            try:
                loader = loader_cls()
                fetch = loader.fetch
                if not getattr(fetch, "gateway_public_read", False):
                    fetch = managed_reader(fetch)
                lookup = {symbol: normalize_crypto_symbol(symbol) for symbol in eligible}
                fetched = fetch(
                    list(dict.fromkeys(lookup.values())), start_date, end_date,
                    interval=source_interval(interval), **options,
                ) or {}
                partial = {s: fetched[c] for s, c in lookup.items() if c in fetched}
                for symbol in eligible:
                    alias = result_aliases.get(symbol)
                    if alias != symbol and alias in fetched:
                        partial[alias] = fetched[alias]
                expected = set(remaining) | {result_aliases.get(code, code) for code in remaining}
                frames = (partial or {}).items()
            except Exception as exc:  # noqa: BLE001 — isolate the failing provider
                for symbol in eligible:
                    record(symbol, serving_source, acquisition_error_kind(exc))
                logger.error(
                    "market-data loader %r failed for %s; trying next source in chain: %s",
                    attempt_src, remaining, type(exc).__name__,
                )
                continue
            partial = {}
            errors = getattr(loader, "fetch_errors", None)
            errors = dict(errors) if isinstance(errors, dict) else {}
            for code, frame in frames:
                if code not in expected or frame is None or getattr(frame, "empty", False):
                    continue
                try:
                    if isinstance(frame, pd.DataFrame):
                        frame = resample_bars(frame, interval)
                except (TypeError, ValueError, KeyError, OverflowError):
                    errors[code] = "invalid_data"
                    continue
                if frame is not None and not getattr(frame, "empty", False):
                    if adjustment and frame_caliber(frame, serving_source, market, code) not in _UNADJUSTED_CALIBERS:
                        errors[code] = "adjustment_unsupported"
                        continue
                    partial[code] = frame
            for symbol in eligible:
                alias = result_aliases.get(symbol, symbol)
                if symbol not in partial and alias not in partial:
                    record(symbol, serving_source, errors.get(lookup[symbol], errors.get(alias, "no_data")))
            if not partial:
                continue
            if used_source is None:
                used_source = serving_source
                provider_cls = loader_cls
            for symbol, df in partial.items():
                data_map[symbol] = df
                symbol_sources[symbol] = (serving_source, loader_cls)
            remaining = [symbol for symbol in remaining
                         if symbol not in partial and result_aliases.get(symbol, symbol) not in partial]

        if used_source and used_source != src:
            logger.info(
                "market-data source %r unavailable for %s; fell back to %r",
                src, src_codes, used_source,
            )
        served_elsewhere = sorted(
            {serve_src for serve_src, _ in symbol_sources.values()} - {used_source}
        )
        if served_elsewhere:
            logger.info(
                "market-data per-symbol fallback: %s served the remaining symbols %r could not",
                served_elsewhere, src,
            )
        return data_map, used_source, provider_cls, symbol_sources

    def _emit(
        symbol: str,
        df: Any,
        *,
        src: str,
        used_source: str | None,
        provider_cls: type | None,
        market: str,
        extra_provenance: dict[str, Any] | None = None,
    ) -> None:
        """Normalize one symbol's frame into ``results`` (+ provenance)."""
        records = [] if as_frames else df.reset_index().to_dict(orient="records")
        for row in records:
            for key, value in row.items():
                row[key] = _json_safe(value)
        results[symbol] = df if as_frames else cap_rows(records, max_rows)
        if include_provenance:
            volume_units = getattr(provider_cls, "volume_units", None) or {}
            frame_attrs = getattr(df, "attrs", None)
            frame_attrs = frame_attrs if isinstance(frame_attrs, dict) else {}
            currency_conversion = frame_attrs.get("currency_conversion")
            if not isinstance(currency_conversion, str) or not currency_conversion:
                currency_conversion = "none"
            entry: dict[str, Any] = {
                "source": used_source or src,
                "requested_source": source,
                "detected_source": src,
                "fallback_used": bool(used_source and used_source != src),
                "currency_conversion": currency_conversion,
                "volume_unit": volume_units.get(market),
                # A loader that converted its series reports the caliber it
                # actually served on the frame; the static (source, market)
                # table is the fallback for unconverted data (#1541).
                "adjustment": frame_caliber(df, used_source or src, market, symbol),
            }
            quote_currency = frame_attrs.get("quote_currency")
            if isinstance(quote_currency, str) and quote_currency:
                entry["quote_currency"] = quote_currency
                entry["quote_currency_basis"] = "source_metadata"
            elif market == "a_share" or market.endswith("_equity"):
                # Settlement currency is not a crypto quote asset (USDT != USD).
                # Only equity market contracts fill an absent source declaration.
                from backtest.engines._market_hooks import code_currency, matched_market

                clean = symbol.strip().upper()
                if not clean.startswith("LOCAL:") and (
                    matched_market(clean) is not None or re.fullmatch(r"\d{6}(?:\.SS)?", clean)
                ):
                    currency = code_currency(clean)
                    if not currency.startswith("UNKNOWN"):
                        entry["quote_currency"] = currency
                        entry["quote_currency_basis"] = "instrument_market_contract"
            for field in ("timezone", "timestamp_basis"):
                if isinstance(frame_attrs.get(field), str) and frame_attrs[field]:
                    entry[field] = frame_attrs[field]
            if extra_provenance:
                entry.update(extra_provenance)
            provenance[symbol] = entry

    for (src, market), src_codes in groups.items():
        data_map, used_source, provider_cls, symbol_sources = _fetch_via_chain(
            src, market, src_codes
        )
        for symbol, df in data_map.items():
            symbol_source, symbol_provider_cls = symbol_sources.get(
                symbol, (used_source, provider_cls)
            )
            _emit(
                symbol, df,
                src=src, used_source=symbol_source, provider_cls=symbol_provider_cls,
                market=market,
            )

    unresolved = [
        code
        for code in codes
        if code not in results and result_aliases[code] not in results
    ]

    # Canadian venue-alias fallback: TSX (.TO) <-> TSX Venture (.V).
    #
    # A company lists on TSX or TSX-V, never both, so when one venue's symbol
    # fails to resolve (e.g. Yahoo 404s HIVE.V after the issuer graduated to
    # the main board), the sibling suffix is the only plausible re-listing.
    # Retry the sibling through the same market chain before giving up, and
    # key the result under the ORIGINAL requested symbol so the grounding/
    # identity gate and callers still see evidence for exactly what was asked.
    if unresolved:
        for code in list(unresolved):
            sibling = _ca_venue_sibling(code)
            if sibling is None:
                continue
            src = detect_source(code) if source == "auto" else source
            if src is None or src in _NO_NETWORK_FALLBACK_SOURCES:
                # Explicit local/tickerall/qveris requests must not silently
                # fall through to a network loader (registry contract).
                continue
            market = _detect_market(code.upper())
            if sibling in results:
                # The sibling was already requested and resolved in this run —
                # alias its bars under the requested code (no extra fetch).
                results[code] = results[sibling]
                if include_provenance:
                    base = provenance.get(sibling, {})
                    provenance[code] = {
                        **base,
                        "detected_source": src,
                        "fallback_used": True,
                        "venue_fallback": True,
                        "resolved_symbol": sibling,
                    }
                logger.info(
                    "market-data venue alias %s -> %s (source=%s)", code, sibling, src,
                )
                unresolved.remove(code)
                continue
            # Sibling not already resolved — targeted re-fetch of just that
            # symbol through the same market's source chain.
            sibling_data, used_source, provider_cls, _ = _fetch_via_chain(
                src, market, [sibling]
            )
            if sibling_data:
                df = next(iter(sibling_data.values()))
                if df is not None and not df.empty:
                    _emit(
                        code, df,
                        src=src, used_source=used_source, provider_cls=provider_cls,
                        market=market,
                        extra_provenance={
                            "venue_fallback": True,
                            "resolved_symbol": sibling,
                        },
                    )
                    logger.info(
                        "market-data venue fallback %s -> %s (source=%s)",
                        code, sibling, src,
                    )
                    unresolved.remove(code)

    if unresolved:
        diagnostics = {}
        for code in unresolved:
            attempts = failures.get(code, [])
            reasons = {attempt["reason"] for attempt in attempts}
            reason = next((key for key in RECOVERY if key in reasons), "unknown_symbol")
            diagnostics[code] = {"attempts": attempts, "reason": reason, "recovery": RECOVERY[reason]}
        if not results and any(item["reason"] in {"network_failure", "fetch_failed", "invalid_data",
                                                   "source_unavailable"} for item in diagnostics.values()):
            results["_source_error"] = True
        results["_unresolved"] = unresolved
        if include_diagnostics:
            results["_diagnostics"] = diagnostics
    if include_provenance and provenance:
        results["_provenance"] = provenance

    return results


def fetch_market_data(
    *, codes: list[str], start_date: str, end_date: str, source: str = "auto",
    interval: str = "1D", max_rows: int = DEFAULT_MAX_ROWS,
    loader_resolver: Callable[[str], type] = get_loader,
    fallback_chain_provider: Callable[[str], list[str]] | None = None,
    max_fallback_attempts: int = 5, include_provenance: bool = False,
    as_frames: bool = False, adjustment: str | None = None, include_diagnostics: bool = False,
) -> dict[str, Any]:
    """Read public snapshots through the same gateway used by pages and streams.

    Full analysis frames and explicit resolver integrations retain the loader
    contract; registered loaders still acquire through the gateway source pool.
    Gateway source workers call the raw normalizer inline, avoiding recursion.

    Args:
        codes: Requested symbols.
        start_date: Inclusive ``YYYY-MM-DD`` start.
        end_date: Inclusive ``YYYY-MM-DD`` end.
        source: Loader name, or ``"auto"`` to route by symbol with fallback.
        interval: Bar size.
        max_rows: Per-symbol JSON row cap (0 = all rows).
        loader_resolver: Source name -> loader class.
        fallback_chain_provider: Test hook replacing the market chain.
        max_fallback_attempts: Attempt budget per group.
        include_provenance: Attach the per-symbol ``_provenance`` block.
        as_frames: Return DataFrames instead of JSON rows.
        adjustment: ``None`` for each source's default caliber, ``"raw"`` for
            unadjusted bars only (see :func:`_fetch_market_data_direct`).

    Returns:
        Per-symbol bars plus ``_provenance`` / ``_unresolved`` /
        ``_diagnostics`` metadata. Sampled symbol values carry the source
        series' final two bars in a separate ``last_rows`` field.

    Raises:
        ValueError: ``adjustment`` is neither ``None`` nor ``"raw"``.
    """
    from src.data_gateway import get_gateway
    from src.data_gateway.reads import owned_source

    _check_adjustment(adjustment)
    params = dict(codes=codes, start_date=start_date, end_date=end_date,
                  source=source, interval=interval, max_rows=max_rows)
    if adjustment is not None:
        # Added only when requested, so a default request keeps its gateway
        # cache identity and a raw one is keyed apart from it.
        params["adjustment"] = adjustment
    default_resolver = loader_resolver is get_loader or getattr(loader_resolver, "gateway_default_resolver", False)
    if (owned_source.get() or as_frames or max_rows == 0 or not default_resolver
            or fallback_chain_provider is not None or max_fallback_attempts != 5):
        return _fetch_market_data_direct(
            **params, loader_resolver=loader_resolver,
            fallback_chain_provider=fallback_chain_provider,
            max_fallback_attempts=max_fallback_attempts,
            include_provenance=include_provenance, as_frames=as_frames, include_diagnostics=include_diagnostics or adjustment is not None,
        )
    response = get_gateway().bars(**params, include_provenance=True)
    payload = response.get("data")
    if not isinstance(payload, dict):
        payload = {"_unresolved": list(codes), "_diagnostics": {
            code: [{"source": "gateway", "reason": "gateway_unavailable",
                    "detail": response.get("error", "Data unavailable")}]
            for code in codes
        }}
    if not include_provenance:
        payload.pop("_provenance", None)
    # Keep the observed reader schema: gateway status never masquerades as a
    # symbol or as a measured market value in the grounding ledger.
    if not include_diagnostics and adjustment is None:
        payload.pop("_diagnostics", None)
    return payload


def fetch_market_data_json(**kwargs: Any) -> str:
    """Fetch market data and return strict JSON."""
    if kwargs.get("source") == "hithink":
        from backtest.loaders.hithink_client import HithinkError, is_configured

        if not is_configured():
            error = HithinkError("missing_key")
            return json.dumps({"ok": False, "error_code": error.code, "error": str(error)})
    kwargs.setdefault("include_diagnostics", True)
    payload = fetch_market_data(**kwargs)
    if not any(not key.startswith("_") for key in payload):
        for code, attempts in list(payload.get("_diagnostics", {}).items()):
            if not isinstance(attempts, list):
                continue
            reasons = {row.get("reason") for row in attempts if isinstance(row, dict)}
            reason = next((key for key in RECOVERY if key in reasons), "unknown_symbol")
            payload["_diagnostics"][code] = {"attempts": attempts, "reason": reason, "recovery": RECOVERY[reason]}
            if reason in {"network_failure", "fetch_failed", "invalid_data", "source_unavailable"}:
                payload["_source_error"] = True
    if payload.get("_unresolved") and not any(not key.startswith("_") for key in payload):
        # Keep the fork's two outcomes for the timeline. MCP and team calls
        # also need an explicit error, otherwise they cache empty reads.
        code = "market_source_error" if payload.get("_source_error") else "market_data_unavailable"
        payload = {
            "status": "error", "ok": False, "error_code": code,
            "error": "No market bars were retrieved. Check _diagnostics before changing the request."
                     + (" Sources unable to serve adjustment='raw' were skipped." if kwargs.get("adjustment") else ""),
            **payload,
        }
    return json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)


_UNADJUSTED_CALIBERS = frozenset({"raw", "na"})
