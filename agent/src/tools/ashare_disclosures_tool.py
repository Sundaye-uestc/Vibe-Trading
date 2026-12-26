"""A-share exchange announcements, with optional HiThink interpretations."""
from __future__ import annotations

import json
import re
from typing import Any

from backtest.loaders import hithink_client as hithink
from src.agent.tools import BaseTool
from src.security.scanner import with_security_warnings
from src.tools.cninfo_announcements_tool import CninfoAnnouncementsTool


def _notice_page(code: str, ctime: str, limit: int, seq: str | None) -> dict:
    listing = hithink.get_data("/api/news/notice/list", {
        "thscode": code, "ctime": ctime, "limit": limit, "classify": "all",
    })
    rows = listing.get("items")
    if not isinstance(rows, list):
        raise hithink.HithinkError()
    notices = []
    for item in rows:
        if not isinstance(item, dict) or not isinstance(item.get("seq"), str) or not item.get("title"):
            raise hithink.HithinkError()
        notices.append({
            "seq": item["seq"], "title": item["title"], "date": item.get("date"),
            "url": item.get("pc_url"), "type": item.get("type"),
        })
    if seq:
        # The detail endpoint accepts only a sequence and does not identify
        # its company. Bind the sequence to this issuer's page before use.
        notice = next((n for n in notices if n["seq"] == seq), None)
        if not notice:
            raise ValueError("Select a seq from this stock's results and reuse the same ctime and limit.")
        detail = hithink.get_data("/api/news/notice/detail", {"seq": seq})
        if detail.get("seq") != seq:
            raise hithink.HithinkError()
        data = {
            "code": code, "announcement": notice,
            "report_period": detail.get("report_period"),
            "summary": detail.get("summary"),
            "monthly_report_interpretation": detail.get("monthly_report_interpretation"),
            "scope": "HiThink interpretation, when available. Use the linked filing to verify original wording.",
        }
    else:
        following = listing.get("next_ctime")
        if following is not None and not isinstance(following, str):
            raise hithink.HithinkError()
        data = {"code": code, "announcements": notices, "count": len(notices), "ctime": ctime,
                "next_ctime": following if notices and following != ctime else None}
    return with_security_warnings(
        {"ok": True, "market": "a_share", "source": "hithink", "data": data},
        fields=("data.announcements.*.title", "data.announcement.title",
                "data.summary.items.*.title", "data.summary.items.*.content"),
    )


class AShareAnnouncementsTool(BaseTool):
    name = "get_ashare_announcements"
    market_identity_argument = "code"
    cache_ttl = 120.0
    description = (
        "Look up A-share company filings (公告) by ticker. Auto uses HiThink (同花顺) when configured, "
        "otherwise Cninfo. For HiThink, pass a returned seq with the same code, ctime and limit to read "
        "the provider interpretation. A summary is distinct from the linked original filing."
    )
    parameters = {
        "type": "object", "required": ["code"],
        "properties": {
            "code": {"type": "string", "description": "A-share stock, for example 300033.SZ."},
            "source": {"type": "string", "enum": ["auto", "hithink", "cninfo"], "default": "auto"},
            "ctime": {"type": "string", "default": "0", "description": "HiThink next_ctime, copied verbatim."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            "seq": {"type": "string", "description": "Optional exact sequence from that stock's HiThink page."},
        },
    }

    def execute(self, **kwargs: Any) -> str:
        try:
            code = hithink.stock_code(kwargs.get("code", ""))
            source = kwargs.get("source", "auto")
            ctime = kwargs.get("ctime", "0")
            seq = kwargs.get("seq")
            limit = int(kwargs.get("limit", 10))
            if source not in ("auto", "hithink", "cninfo") or not 1 <= limit <= 50:
                raise ValueError("Expected source auto, hithink or cninfo and limit 1-50.")
            if not isinstance(ctime, str) or not ctime.strip() or len(ctime) > 128:
                raise ValueError("Use the original next_ctime as a string.")
            if seq is not None and (not isinstance(seq, str) or seq in {".", ".."}
                                    or not re.fullmatch(r"[a-zA-Z0-9._~+=-]{1,160}", seq)):
                raise ValueError("Expected a seq from the announcement list.")
            specific = seq is not None or ctime != "0"
            if specific and source == "cninfo":
                raise ValueError("seq and ctime apply only to HiThink announcements.")
            fallback_reason = None
            if specific or source == "hithink" or (source == "auto" and hithink.is_configured()):
                try:
                    page = _notice_page(code, ctime, limit, seq)
                    if specific or source == "hithink" or page["data"]["count"]:
                        return json.dumps(page, ensure_ascii=False)
                    fallback_reason = "no_data"
                except hithink.HithinkError as exc:
                    if specific or source == "hithink":
                        raise
                    fallback_reason = exc.code
            result = json.loads(CninfoAnnouncementsTool().execute(code=code[:6], page_size=limit))
            if result.get("ok"):
                result["data"]["code"] = code
            if fallback_reason:
                result["fallback"] = {"from": "hithink", "reason": fallback_reason}
            return json.dumps(result, ensure_ascii=False)
        except (hithink.HithinkError, ValueError, TypeError, OverflowError) as exc:
            return json.dumps({"ok": False, "error_code": getattr(exc, "code", "invalid_request"), "error": str(exc)})
