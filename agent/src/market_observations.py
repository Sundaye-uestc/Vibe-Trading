"""Small projections of tool results shared by local agents, teams and MCP."""

from __future__ import annotations

import json
import re
from typing import Any

# Keep provider exceptions, credentials and response bodies out of diagnostics.
RECOVERY = {
    "source_busy": "This source is handling another request. Wait or try another configured provider.",
    "adjustment_unsupported": "This provider cannot serve the requested raw prices. Choose an unadjusted source.",
    "network_failure": "Check connectivity or choose another source.",
    "fetch_failed": "The provider request failed. Try another source.",
    "invalid_data": "The source returned unusable data. Cross-check with another provider.",
    "no_data": "No bars were returned. Check the trading calendar, symbol and requested range.",
    "unsupported_interval": "Try a supported interval or another provider.",
    "source_unavailable": "Check source configuration, credentials and optional dependencies.",
    "unknown_symbol": "Use search_symbol to verify the instrument and listing venue first.",
}


class MarketReceipt(str):
    """Short model-facing text with the host's original observations for this invocation.

    The additional data never comes from a model-selected path. It lives only
    until the dispatcher has taken its redacted observation for grounding.
    """
    observations: str

    def __new__(cls, visible: str, observations: str):
        instance = super().__new__(cls, visible)
        instance.observations = observations
        return instance


def market_result_for_evidence(name: str, result: Any) -> str | None:
    """Keep large bar histories available to the existing verification ledger."""
    if name == "get_market_data" and isinstance(result, MarketReceipt):
        from src.tools.redaction import redact_tool_result
        return redact_tool_result(result.observations)
    return None


def receipt_bars(payload: dict, requested: Any) -> dict:
    """Restore source-linked ending bars when replaying a saved text receipt.

    Never follow the paths in a receipt or authorize an extra symbol from a
    summary. The visible rollups (totals, counts, high and low) are not bars.
    """
    summary = payload.get("_summary")
    if (not isinstance(payload.get("_result_file"), dict) or not isinstance(summary, dict)
            or not isinstance(requested, (list, tuple))):
        return payload
    result = dict(payload)
    sources = payload.get("_provenance")
    sources = dict(sources) if isinstance(sources, dict) else {}
    for symbol in requested:
        if not isinstance(symbol, str) or symbol.startswith("_") or symbol in payload:
            continue
        row = summary.get(symbol)
        if not isinstance(row, dict):
            continue
        info = sources.get(symbol, row.get("provenance"))
        if (not isinstance(info, dict) or not info.get("source")
                or row.get("provenance", info) != info):
            continue
        bars = row.get("last_rows")
        if (isinstance(bars, list) and 0 < len(bars) <= 2
                and all(isinstance(bar, dict) for bar in bars) and row.get("last_row", bars[-1]) == bars[-1]):
            result[symbol] = bars
            sources[symbol] = info
    if sources:
        result["_provenance"] = sources
    return result


def observed_rows(panel: Any) -> Any:
    """Restore the last consecutive pair without counting a sampled bar twice."""
    if not isinstance(panel, dict):
        return panel
    rows = panel.get("data")
    tail = panel.get("last_rows")
    if (panel.get("truncated") is True and isinstance(rows, list) and rows
            and isinstance(tail, list) and len(tail) == 2 and rows[-1] == tail[-1]
            and rows[-2:] != tail):
        return [*rows[:-1], *tail]
    return rows


def market_issue_preview(result: str) -> str | None:
    """Project one actionable failure into the 200-character tool timeline."""
    if '"_diagnostics"' not in result:
        return None
    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return None
    diagnostics = payload.get("_diagnostics") if isinstance(payload, dict) else None
    if not isinstance(diagnostics, dict) or not diagnostics:
        return None
    from backtest.loaders.registry import VALID_SOURCES

    # Show only the sources and symbols that actually had the displayed issue.
    for reason in RECOVERY:
        sources = []
        missing = []
        for symbol, detail in diagnostics.items():
            if not isinstance(detail, dict) or detail.get("reason") != reason:
                continue
            attempts = detail.get("attempts")
            if not isinstance(attempts, list):
                continue
            if (len(missing) < 3 and len(symbol) <= 24 and re.fullmatch(
                    r"(?:local:)?(?!sk-|ark-|gh[pous]_)\^?[a-z0-9]+(?:[./=_-][a-z0-9]+){0,3}", symbol, re.I | re.ASCII)):
                missing.append(symbol)
            for attempt in attempts:
                if not isinstance(attempt, dict) or attempt.get("reason") != reason:
                    continue
                source = attempt.get("source")
                if (isinstance(source, str) and source in VALID_SOURCES and len(source) <= 20
                        and source not in sources and len(sources) < 3):
                    sources.append(source)
        if sources or missing:
            preview = {"market_issue": reason, "sources": sources, "missing": missing}
            text = json.dumps(preview, separators=(",", ":"))
            while len(text) > 200:
                (missing if len(missing) > 1 else sources).pop()
                text = json.dumps(preview, separators=(",", ":"))
            return text
    return None
