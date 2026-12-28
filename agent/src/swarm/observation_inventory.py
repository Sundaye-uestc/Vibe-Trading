"""Compact availability receipts, kept separate from market-read authorization."""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any, Mapping
from urllib.parse import urlsplit

from src.instrument_query import TREASURY_TENORS
from src.swarm.market_evidence import checked_bars, checked_snapshot, valid_id, verified_source, _observed_number

# Only the response contracts of these first-party readers qualify. Search
# output, arbitrary tool JSON, file contents and agents' reports never qualify.
PUBLIC_TOOLS = {
    "get_macro_series": ("src.tools.fred_macro_tool", "FredMacroTool", "fred"),
    "get_cot_positions": ("src.tools.cot_positions_tool", "CotPositionsTool", "cftc"),
    "get_public_series": ("src.tools.public_series_tool", "PublicSeriesTool", "world_gold_council"),
}


def _text(value: Any, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def official_source_url(source: str, value: Any) -> bool:
    hosts = {"fred": "fred.stlouisfed.org", "cftc": "publicreporting.cftc.gov",
             "world_gold_council": "www.gold.org"}
    if not isinstance(value, str) or len(value) > 512 or re.search(r"[\s()<>\[\]\\]", value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme == "https" and url.netloc == hosts.get(source)
    except ValueError:
        return False


def public_observation(tool: str, args: Mapping[str, Any], decoded: Any) -> dict | None:
    if not isinstance(decoded, dict) or decoded.get("ok") is not True or decoded.get("skipped"):
        return None
    data = decoded.get("data")
    if not isinstance(data, dict) or tool not in PUBLIC_TOOLS or decoded.get("source") != PUBLIC_TOOLS[tool][2]:
        return None
    series = data.get("series_id")
    if not valid_id(series):
        return None
    requested = args.get("contract_code" if tool == "get_cot_positions" else "series_id")
    if tool == "get_cot_positions" and not str(requested or "").strip():
        # A unique market-name lookup resolves inside the trusted CFTC reader.
        # Ambiguous discovery results contain only candidates, never observations.
        if not args.get("market") or not re.fullmatch(r"[A-Z0-9]{6}", series):
            return None
    elif not isinstance(requested, str) or requested.strip().upper() != series.upper():
        return None
    url = _text(decoded.get("source_url"), 512)
    if not official_source_url(decoded["source"], url):
        return None
    rows = data.get("observations")
    if not isinstance(rows, list):
        return None
    latest = None
    for row in rows:
        if not isinstance(row, dict) or not _observed_number(row.get("value")):
            continue
        try:
            day = date.fromisoformat(row["date"]).isoformat()
        except (TypeError, KeyError, ValueError):
            continue
        if latest is None or day >= latest[0]:
            latest = (day, row["value"])
    if latest is None:
        return None
    return {
        "series_id": series, "title": _text(data.get("title"), 150),
        "field": _text(data.get("field"), 64) or "value",
        "source": decoded["source"], "source_url": url,
        "date": latest[0], "value": latest[1], "unit": _text(data.get("unit"), 64),
        "frequency": _text(data.get("frequency"), 64),
        "retrieved_at": _text(decoded.get("retrieved_at"), 48),
        "published_at": _text(data.get("published_at"), 48), "scope": _text(data.get("scope"), 96),
    }


def latest_inventory(receipts: list[dict]) -> list[dict]:
    """One latest reading per exact series/source/frequency, regardless of role."""
    result = {}
    for receipt in receipts:
        if receipt.get("tool") == "get_market_data":
            bars = checked_bars(receipt.get("bars"))
            quoted = [bar for bar in bars if "close" in bar]
            symbol = receipt.get("symbol")
            provenance = receipt.get("provenance")
            if not quoted or not isinstance(symbol, str) or not verified_source(provenance, symbol):
                continue
            bar = max(quoted, key=lambda b: b["trade_date"])
            from backtest.loaders.base import is_intraday_interval

            stamp = bar["trade_date"]
            if not is_intraday_interval(receipt.get("interval", "1D")):
                stamp = stamp[:10]
            row = {"series_id": symbol, "source": provenance["source"], "field": "close",
                   "date": stamp, "value": bar["close"],
                   "unit": provenance.get("quote_currency", ""), "frequency": receipt.get("interval", "")}
        elif receipt.get("tool") == "get_ashare_quote":
            symbol = receipt.get("symbol")
            provenance = receipt.get("provenance")
            if not verified_source(provenance, symbol):
                continue
            quote = checked_snapshot(symbol, provenance["source"], receipt.get("snapshot"))
            if not quote:
                continue
            row = {"series_id": symbol, "source": provenance["source"], "field": "last_price",
                   "date": quote["as_of"], "value": quote["last_price"], "unit": quote["currency"],
                   "frequency": "snapshot"}
        elif receipt.get("tool") in PUBLIC_TOOLS:
            row = receipt.get("observation")
            if not isinstance(row, dict) or not valid_id(row.get("series_id")) or not _observed_number(row.get("value")):
                continue
            if (row.get("source") != PUBLIC_TOOLS[receipt["tool"]][2]
                    or not official_source_url(row["source"], row.get("source_url"))):
                continue
            try:
                date.fromisoformat(row["date"])
            except (TypeError, KeyError, ValueError):
                continue
            row = {k: _text(row.get(k), length) for k, length in (
                ("series_id", 128), ("source", 64), ("title", 150), ("unit", 64), ("frequency", 64),
                ("source_url", 512), ("date", 10), ("published_at", 48), ("retrieved_at", 48), ("scope", 96)
            )} | {"field": _text(row.get("field"), 64) or "value", "value": row["value"]}
        else:
            continue
        row.update({k: receipt[k] for k in ("tool", "task_id", "agent_id", "call_id")})
        key = (row["tool"], row["series_id"], row["source"], row["frequency"])
        if key not in result or row["date"] >= result[key]["date"]:
            result[key] = row
    return list(result.values())


INVENTORY_INSTRUCTION = (
    "These are successful host-recorded team observations. Reconcile every data-gap claim against "
    "the exact series, field, frequency and date, including observations from other roles. "
    "An individual reviewer not rechecking a series is distinct from the team having no data. "
    "A proxy quote, another reporting period or a related instrument does not establish the requested metric. "
    "State the specific missing input or period; avoid blanket claims that no data source exists. "
    "To make a quantitative price claim, use the parent’s usual instrument identity checks."
)


def prompt_inventory(rows: list[dict]) -> str:
    if not rows:
        return ""
    return "\n".join(["## Observed series across the team", INVENTORY_INSTRUCTION,
                      json.dumps(rows, ensure_ascii=False, separators=(",", ":"))])


# A categorical assertion about the *entire* run is different from a genuine
# scoped gap (e.g. an ETF has prices but no flow data, or today's release is pending).
_BLANKET = re.compile(
    r"(?:本次(?:运行|研究|评审)?|本轮(?:运行|评审)?|全队|整个团队|委员会)"
    r"[\s*]*(?:均|全都|全部|一律|完全)[\s*]*(?:无|没有|缺少|缺乏)(?:任何|可用)?(?:数据源|数据来源|工具观测)"
    r"|\b(?:no data sources? (?:were |are )?available (?:to the (?:whole )?(?:team|committee)|for (?:this|the entire) run)"
    r"|(?:the (?:whole |entire )?(?:team|committee)|this run) (?:had|has) no (?:available )?data sources?)", re.I,
)
_DENIAL = re.compile(r"(?:无(?:可用)?数据|没有(?:任何|可用)?数据|未(?:能)?(?:取得|获取|取到|查到)|"
                     r"未核验|无来源|缺失|缺乏数据|数据不可得|unavailable|missing|no (?:available )?(?:data|source|observations?)|"
                     r"(?:not|never) (?:fetched|observed|retrieved|available))", re.I)
def _labels(row: dict) -> set[str]:
    """Exact identifiers, publisher labels and established maturity aliases."""
    series = row["series_id"].upper()
    labels = {series}
    if row.get("title"):
        labels.add(row["title"])
    # Reuse the ledger's typed Treasury metadata. A nominal index observation
    # never covers real yields, a different tenor, or another country's rates.
    nominal = TREASURY_TENORS.get(series.removesuffix(".US"), set())
    if row["source"] == "fred" and (m := re.fullmatch(r"DGS(\d+)(MO)?", series)):
        nominal = {(int(m[1]), "month" if m[2] else "year")}
    for maturity, period in nominal:
        if period == "year":
            labels.update({f"{maturity}年期美债收益率", f"美国{maturity}年期国债收益率",
                           f"{maturity}Y名义收益率", f"{maturity}-year Treasury yield"})
            if maturity >= 10:
                labels.update({"名义长端利率", "长端名义利率", "美国名义长端利率",
                               "long-term nominal Treasury yield"})
    return {label.casefold().strip() for label in labels if label}


def coverage_conflict(text: str, inventory: list[dict]) -> dict | None:
    """Check availability assertions only for a matching, unqualified series.

    A receipt for an ETF's close does not contradict a lack of that ETF's
    creations, intraday tape, or its observation on a different date. Require
    a full subject match; mentions elsewhere in a sentence grant no evidence.
    """
    if not inventory or not _DENIAL.search(text):
        return None
    labels = {name: row for row in inventory for name in _labels(row)}
    for sentence in re.split(r"[。！？；;\n]|(?<=[a-z])\.\s+", text):
        if not _DENIAL.search(sentence):
            continue
        clean = sentence.replace("*", "").replace("`", "").strip(" -#|")
        blanket = _BLANKET.search(clean)
        if blanket:
            subjects = clean[:blanket.start()].strip(" ，,。.：:-—")
            # If the sentence names particular fields, only a matching field
            # can contradict it. An independent roll-up of empty categories
            # should survive when there are prices for other instruments.
            if not subjects and not clean[blanket.end():].strip(" .!。"):
                return {"code": "team_observation_conflict", "claim": clean[:320],
                        "message": "The team has observed series. State the exact missing field and period."}
            parts = re.split(r"[、，,]|——|\s+and\s+", subjects, flags=re.I)
        else:
            match = re.fullmatch(
                r"(?P<suffix>.+?)\s*[:：]?\s*(?:数据|系列|observations?|data)?\s*(?:无(?:可用)?数据(?:源)?|未取到|"
                r"未获取|不可得|缺失|(?:was |were |is |are )?(?:missing|unavailable|not (?:observed|retrieved|available)))"
                r"[!.]?|(?:未(?:取得|获取|取到)|no (?:data|observations?) (?:for|on))\s*(?P<prefix>.+?)(?:的数据|观测)?[!.]?",
                clean, re.I)
            if not match:
                continue
            parts = [match["prefix"] or match["suffix"]]
        for part in parts:
            row = labels.get(part.strip(" ：:-—").casefold())
            if row:
                return {"code": "team_observation_conflict", "claim": clean[:320],
                        "message": f"{row['series_id']} has a {row['field']} observation from {row['source']} "
                                   f"dated {row['date']}. Distinguish a missing field, period, or source "
                                   "from an observed series."}
    return None
