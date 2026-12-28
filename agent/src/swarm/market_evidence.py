"""Bounded observations captured at the worker's tool execution boundary."""

from __future__ import annotations

import json
import math
import re
import threading
from datetime import datetime
from typing import Any, Mapping

from src.market_observations import observed_rows, receipt_bars


MAX_SERIES = 32
MAX_BARS = 32
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_OHLC = ("open", "high", "low", "close", "volume")


def _observed_number(value: Any) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def checked_bars(rows: Any) -> list[dict]:
    """Copy only finite observed fields from dated rows; never default a missing field to zero."""
    if not isinstance(rows, list):
        return []
    output = []
    for row in rows[-MAX_BARS:]:
        if not isinstance(row, dict) or not isinstance(row.get("trade_date"), str):
            continue
        stamp = row["trade_date"]
        try:
            datetime.fromisoformat(stamp)
        except ValueError:
            continue
        fields = {key: row[key] for key in _OHLC if _observed_number(row.get(key))}
        if fields.keys() - {"volume"}:
            output.append({"trade_date": stamp, **fields})
    return output


def valid_id(value: Any) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def verified_source(provenance: Any, symbol: str) -> bool:
    """A worker's own local data file cannot supply independent market evidence."""
    return (isinstance(provenance, dict) and valid_id(provenance.get("source"))
            and provenance["source"].casefold() not in {"auto", "unknown", "local"}
            and not provenance.get("venue_fallback")
            and provenance.get("resolved_symbol", symbol) == symbol)


def checked_snapshot(symbol: Any, source: Any, data: Any) -> dict | None:
    """Project only a positive, exchange-matched last trade with a zoned timestamp."""
    if (not isinstance(symbol, str) or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", symbol)
            or source not in ("hithink", "tencent") or not isinstance(data, dict)
            or data.get("code") != symbol or data.get("currency") != "CNY"):
        return None
    value = data.get("last_price")
    stamp = data.get("as_of")
    if not _observed_number(value) or value <= 0 or not isinstance(stamp, str):
        return None
    try:
        instant = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if instant.tzinfo is None:
        return None
    return {"code": symbol, "currency": "CNY", "as_of": instant.isoformat(), "last_price": value}


def snapshot_result(args: Mapping[str, Any], payload: Any) -> dict | None:
    """Check the actual response before it can enter a worker or main ledger."""
    if (not isinstance(payload, dict) or payload.get("ok") is not True or payload.get("skipped")
            or payload.get("success") is False or payload.get("error")
            or payload.get("status", "ok") not in ("ok", "success")
            or payload.get("market") != "a_share" or args.get("source", "auto") not in ("auto", payload.get("source"))):
        return None
    symbol = str(args.get("code") or "").strip().upper()
    return checked_snapshot(symbol, payload.get("source"), payload.get("data"))


class SwarmMarketEvidence:
    """One launcher-owned collection; workers cannot edit it by writing files."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._series: list[dict] = []

    def capture(self, run_id: str, agent_id: str, task_id: str, call_id: str,
                args: Mapping[str, Any], raw_result: str) -> None:
        if not all(valid_id(v) for v in (run_id, agent_id, task_id, call_id)):
            return
        if not isinstance(args.get("codes"), list):
            return
        try:
            result = json.loads(raw_result)
        except (ValueError, TypeError):
            return
        if isinstance(result, dict):
            result = receipt_bars(result, args["codes"])
        if not isinstance(result, dict) or not isinstance(result.get("_provenance"), dict):
            return
        if (result.get("ok") is False or result.get("success") is False or result.get("skipped")
                or str(result.get("status", "")).casefold() in {"error", "failed", "cancelled", "failure"}):
            return
        for symbol in args["codes"][:MAX_SERIES]:
            if not isinstance(symbol, str):
                continue
            prov = result["_provenance"].get(symbol)
            if not verified_source(prov, symbol):
                continue
            panel = result.get(symbol)
            bars = checked_bars(observed_rows(panel))
            if not bars:
                continue
            item = {"run_id": run_id, "agent_id": agent_id, "task_id": task_id, "call_id": call_id,
                    "tool": "get_market_data", "symbol": symbol, "interval": str(args.get("interval", "1D")),
                    "provenance": {key: prov[key] for key in ("source", "currency_conversion", "quote_currency",
                                                             "adjustment", "volume_unit") if valid_id(prov.get(key))},
                    "bars": bars}
            self._store(item)

    def capture_snapshot(self, run_id: str, agent_id: str, task_id: str, call_id: str,
                         args: Mapping[str, Any], raw_result: str) -> None:
        if not all(valid_id(v) for v in (run_id, agent_id, task_id, call_id)):
            return
        try:
            result = json.loads(raw_result)
        except (ValueError, TypeError):
            return
        quote = snapshot_result(args, result)
        if quote:
            self._store({"run_id": run_id, "agent_id": agent_id, "task_id": task_id, "call_id": call_id,
                         "tool": "get_ashare_quote", "symbol": quote["code"], "interval": "snapshot",
                         "provenance": {"source": result["source"]}, "snapshot": quote})

    def capture_public(self, run_id: str, agent_id: str, task_id: str, call_id: str,
                       tool: Any, args: Mapping[str, Any], raw_result: str) -> None:
        from src.swarm.observation_inventory import PUBLIC_TOOLS, public_observation

        tool_name = getattr(tool, "name", "")
        reader = PUBLIC_TOOLS.get(tool_name)
        if not reader or (type(tool).__module__, type(tool).__name__) != reader[:2]:
            return
        if not all(valid_id(v) for v in (run_id, agent_id, task_id, call_id)):
            return
        try:
            observation = public_observation(tool_name, args, json.loads(raw_result))
        except (ValueError, TypeError):
            return
        if observation:
            self._store({"run_id": run_id, "agent_id": agent_id, "task_id": task_id,
                         "call_id": call_id, "tool": tool_name, "observation": observation})

    def _store(self, item: dict) -> None:
        # Repeats from multiple roles must not exhaust the budget before a new
        # public indicator or ticker arrives. Keep bounded histories per type.
        def key(entry: dict) -> tuple:
            if entry["tool"] in ("get_market_data", "get_ashare_quote"):
                return (entry["run_id"], entry["tool"], entry["symbol"], entry["interval"], entry["provenance"]["source"])
            return (entry["run_id"], entry["tool"], entry["observation"]["series_id"], entry["observation"]["frequency"])

        def coverage(entry: dict) -> tuple[str | datetime, int]:
            if entry["tool"] == "get_ashare_quote":
                return datetime.fromisoformat(entry["snapshot"]["as_of"]), 1
            if entry["tool"] == "get_market_data":
                return max(bar["trade_date"] for bar in entry["bars"]), len(entry["bars"])
            return entry["observation"]["date"], 1

        with self._lock:
            for i, saved in enumerate(self._series):
                if key(saved) == key(item):
                    if coverage(item) >= coverage(saved):
                        self._series[i] = item
                    return
            if sum(e["run_id"] == item["run_id"] and e["tool"] == item["tool"] for e in self._series) < MAX_SERIES:
                self._series.append(item)

    def snapshot(self, run_id: str) -> list[dict]:
        with self._lock:
            return [series for series in self._series if series["run_id"] == run_id]
