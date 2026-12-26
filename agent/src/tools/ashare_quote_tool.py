"""Latest A-share trade with explicit source, exchange and snapshot time."""
from __future__ import annotations

import json
import math
from typing import Any

from backtest.loaders import hithink_client as hithink
from backtest.loaders import registry
from src.agent.tools import BaseTool
from src.tools.tencent_quote_tool import _tencent_quote


def _tencent_snapshot(code: str) -> dict:
    row = _tencent_quote([code]).get(code[:6])
    if not row or not math.isfinite(row["price"]) or row["price"] <= 0:
        raise ValueError("No latest trade for this symbol.")
    return {
        "code": code, "currency": "CNY", "as_of": row.get("as_of"), "last_price": row["price"],
        "open_price": row["open"] or None, "high_price": row["high"] or None, "low_price": row["low"] or None,
        "prev_price": row["last_close"] or None, "price_change": row["change_amt"],
        "price_change_ratio_pct": row["change_pct"],
    }


class AShareQuoteTool(BaseTool):
    name = "get_ashare_quote"
    market_identity_argument = "code"
    repeatable = True
    cache_ttl = 15.0
    description = (
        "Read the latest A-share stock quote as a snapshot from Tencent or HiThink (同花顺). "
        "Use last_price in CNY and the returned as_of timestamp; a snapshot is not a confirmed daily close. "
        "For historical bars use get_market_data."
    )
    parameters = {
        "type": "object", "required": ["code"],
        "properties": {
            "code": {"type": "string", "description": "A-share stock with exchange suffix, e.g. 600519.SH."},
            "source": {"type": "string", "enum": ["auto", "hithink", "tencent"], "default": "auto"},
        },
    }

    def execute(self, **kwargs: Any) -> str:
        try:
            code = hithink.stock_code(kwargs.get("code", ""))
        except ValueError as exc:
            return json.dumps({"ok": False, "error": str(exc)})
        source = kwargs.get("source", "auto")
        if source not in ("auto", "tencent", "hithink"):
            return json.dumps({"ok": False, "error": "Expected source auto, hithink or tencent."})
        if source == "auto":
            registry.refresh_source_order_overrides()
            candidates = [name for name in registry.FALLBACK_CHAINS["a_share"]
                          if name == "tencent" or (name == "hithink" and hithink.is_configured())]
        else:
            candidates = [source]
        failures = {}
        for name in candidates:
            try:
                quote = hithink.snapshot(code) if name == "hithink" else _tencent_snapshot(code)
                return json.dumps({
                    "ok": True, "source": name, "market": "a_share", "data": quote,
                    "fallback": failures or None,
                }, ensure_ascii=False, allow_nan=False)
            except hithink.HithinkError as exc:
                failures[name] = exc.code
                if source == "hithink":
                    return json.dumps({"ok": False, "source": name, "error_code": exc.code, "error": str(exc)})
            except (OSError, ValueError, TypeError, IndexError, OverflowError):
                failures[name] = "unavailable"
        return json.dumps({"ok": False, "error_code": "market_data_unavailable",
                           "error": "No current stock quote was returned.", "sources": failures})
