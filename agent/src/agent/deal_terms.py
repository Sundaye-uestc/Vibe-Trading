"""Keep per-share corporate deal terms separate from exchange quotes."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Iterator

# A short description of a negotiated transfer can occur in a corporate
# disclosure, an attributed excerpt or a direct statement. Binding both the
# subject and the unit prevents an unrelated amount authorizing the figure.
_DEAL = re.compile(
    r"(?P<subject>[\u3400-\u9fffA-Za-z0-9]{0,60}?)"
    r"(?:的)?(?:股权|股份)(?:协议)?转让(?:协议[》」”]?\s*[，,、:]?\s*(?:转让)?)?"
    r"价(?:格)?\s*[*`]*\s*(?:为|是|约|[:：])?\s*[*`]*"
    r"(?P<amount>\d{1,12}(?:\.\d{1,8})?)\s*(?P<unit>美元|港元|人民币|元)\s*[/／]\s*股"
)
_ATTRIBUTION = re.compile(r"(?:(?:摘要|报道|公告|媒体|新闻|原文)(?:中)?(?:披露|显示|指出|提到|提及|称)|^关于)")
_AMBIGUOUS = re.compile(r"(?:分期|第[一二三四五六七八九十\d]+期|首期|分批|分别|各自|此前|原为|调整前|调整后)")


def _subject(raw: str) -> str:
    return _ATTRIBUTION.split(raw)[-1]


def reported_deal_prices(tool: str, payload: dict[str, Any]) -> Iterator[tuple[str, str, Decimal]]:
    """Read only explicit terms in individual source passages, never the query."""
    if payload.get("ok") is False or payload.get("status") == "error" or payload.get("skipped"):
        return
    if tool == "web_search":
        articles = payload.get("results")
    elif tool == "get_stock_news" and isinstance(payload.get("data"), dict):
        articles = payload["data"].get("articles")
    elif tool == "read_url":
        articles = [{"snippet": payload.get("content")}]
    else:
        return
    if not isinstance(articles, list):
        return
    for article in articles[:100]:
        if not isinstance(article, dict) or not isinstance(article.get("snippet"), str):
            continue
        snippet = article["snippet"][:12000]
        if "转让" not in snippet:
            continue
        for sentence in re.split(r"[。！？；;\n]", snippet):
            if sentence.count("转让价") > 1 or _AMBIGUOUS.search(sentence):
                continue
            matches = list(_DEAL.finditer(sentence))
            if len(matches) != 1:
                continue
            match = matches[0]
            subject = _subject(match["subject"])
            if len(subject) < 2:
                continue
            unit = match["unit"]
            amount = Decimal(match["amount"])
            yield subject, unit, amount
            # "星云同日公告称，...《成都星云科技股份有限公司股份转让协议》"
            # supplies an explicit short name in the same sentence.
            alias = re.match(r"([\u3400-\u9fffA-Za-z0-9]{2,16}?)(?:同日|今日|昨日)?公告称", sentence)
            if alias and alias[1] in subject:
                yield alias[1], unit, amount


def separate_deal_prices(
    segment: str, reported: dict[tuple[str, str], set[Decimal]],
) -> tuple[str, list[dict[str, Any]]]:
    """Check only the deal spans; preserve nearby market quotes for OHLC validation."""
    if "转让" not in segment:
        return segment, []
    issues = []

    def check(match: re.Match[str]) -> str:
        subject = _subject(match["subject"])
        amount = Decimal(match["amount"])
        prices = reported.get((subject, match["unit"]))
        if len(subject) < 2 or prices != {amount} or _AMBIGUOUS.search(segment):
            issues.append({
                "code": "numeric_claim_unavailable", "field": "share_transfer_price",
                "claim": match[0], "value": float(amount),
                "message": "A negotiated share transfer requires a matching company, unit and price in the "
                           "reported terms. Cite the disclosure or omit the figure. A stock quote cannot verify it.",
            })
        # Preserve everything up to the amount: a nearby observed quote may
        # include a currency word, price verb or numeric instrument code.
        return match[0][:match.start("amount") - match.start()] + " " * (match.end() - match.start("amount"))

    return _DEAL.sub(check, segment), issues
