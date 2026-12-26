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

logger = logging.getLogger(__name__)

DEFAULT_MAX_ROWS = 250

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
    }


def _json_safe(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def fetch_market_data(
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
) -> dict[str, Any]:
    """Fetch normalized OHLCV data through the repository loader layer.

    When ``source="auto"`` (or any resolved source), if the chosen loader
    raises during :meth:`fetch` the call falls through to the next source in
    the market's :data:`backtest.loaders.registry.FALLBACK_CHAINS` (e.g. crypto
    OKX → Binance → CCXT → Yahoo). At most ``max_fallback_attempts`` retries
    are attempted before the symbol is recorded as ``_unresolved``.

    With ``include_provenance=True`` each symbol carries ``_provenance``
    metadata including ``volume_unit`` — the unit of the ``volume`` column as
    declared by the serving loader for that market (``"lots"`` = board lots of
    100 shares, ``"shares"`` = single shares, ``None`` = undeclared). Volume
    units are source- and market-dependent (HKUDS/Vibe-Trading#1062), so
    consumers must read this field instead of assuming a unit.
    """
    from backtest.engines._market_hooks import _detect_market
    from backtest.loaders.base import NoAvailableSourceError, resample_bars, source_interval
    from backtest.loaders.registry import (
        FALLBACK_CHAINS,
        _NO_NETWORK_FALLBACK_SOURCES,
        get_source_order_override,
        price_caliber,
        refresh_source_order_overrides,
    )

    # Pick up MARKET_DATA_ORDER_* overrides that appeared after this module's
    # import (e.g. ~/.vibe-trading/.env loaded lazily, or a Settings PUT in
    # another code path). Snapshot-gated: no-op when nothing changed.
    refresh_source_order_overrides()

    results: dict[str, Any] = {}
    provider_failure = False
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
        if src in market_chain:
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
        nonlocal provider_failure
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
        data_map: dict[str, Any] = {}
        symbol_sources: dict[str, tuple[str, type]] = {}
        used_source: str | None = None
        provider_cls: type | None = None
        remaining = list(dict.fromkeys(src_codes))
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
            except NoAvailableSourceError as exc:
                logger.debug("loader %r unavailable: %s", attempt_src, exc)
                continue
            except Exception as exc:  # noqa: BLE001 — resolver may raise for non-network reasons
                provider_failure = True
                logger.debug("loader %r resolver failed: %s", attempt_src, exc)
                continue
            try:
                loader = loader_cls()
                # Weekly/monthly bars are built from daily bars at this
                # boundary, keeping all loader sources consistent.
                partial = loader.fetch(
                    remaining,
                    start_date,
                    end_date,
                    interval=source_interval(interval),
                )
                expected = set(remaining) | {result_aliases.get(code, code) for code in remaining}
                partial = {
                    code: resample_bars(frame, interval)
                    if isinstance(frame, pd.DataFrame)
                    else frame
                    for code, frame in (partial or {}).items()
                    if code in expected and frame is not None and not getattr(frame, "empty", False)
                }
            except Exception as exc:  # noqa: BLE001 — contained per-symbol fallback
                provider_failure = True
                logger.error(
                    "market-data loader %r failed for %s; trying next source in chain: %s",
                    attempt_src, remaining, exc,
                )
                continue
            if not partial:
                continue
            if used_source is None:
                used_source = attempt_src
                provider_cls = loader_cls
            for symbol, df in partial.items():
                data_map[symbol] = df
                symbol_sources[symbol] = (attempt_src, loader_cls)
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
        records = df.reset_index().to_dict(orient="records")
        for row in records:
            for key, value in row.items():
                row[key] = _json_safe(value)
        results[symbol] = cap_rows(records, max_rows)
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
                "adjustment": price_caliber(used_source or src, market),
            }
            quote_currency = frame_attrs.get("quote_currency")
            if isinstance(quote_currency, str) and quote_currency:
                entry["quote_currency"] = quote_currency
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
                        "source": base.get("source", src),
                        "requested_source": source,
                        "detected_source": src,
                        "fallback_used": True,
                        "currency_conversion": "none",
                        "volume_unit": base.get("volume_unit"),
                        "adjustment": base.get("adjustment", price_caliber(src, market)),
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
        if not results and provider_failure:
            results["_source_error"] = True
        results["_unresolved"] = unresolved
    if include_provenance and provenance:
        results["_provenance"] = provenance

    return results


def fetch_market_data_json(**kwargs: Any) -> str:
    """Fetch market data and return strict JSON."""
    if kwargs.get("source") == "hithink":
        from backtest.loaders.hithink_client import HithinkError, is_configured

        if not is_configured():
            error = HithinkError("missing_key")
            return json.dumps({"ok": False, "error_code": error.code, "error": str(error)})
    return json.dumps(fetch_market_data(**kwargs), ensure_ascii=False, indent=2, allow_nan=False)
