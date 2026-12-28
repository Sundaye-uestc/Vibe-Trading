"""Dated observations from public primary-source statistical releases.

Each catalog entry specifies a publisher, release family, unit and extraction
rule. Read the public release itself; a headline on an index or a search
snippet does not establish a value. These are latest published observations,
not a historical point-in-time database.
"""
from __future__ import annotations

import calendar
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from backtest.loaders._http import throttled_get
from src.agent.tools import BaseTool


@dataclass(frozen=True)
class MonthlyRelease:
    title: str
    index: str
    path_pattern: str
    unit: str


_HOST = "https://www.gold.org"
_CATALOG = {
    "WGC_CENTRAL_BANK_NET_PURCHASES": MonthlyRelease(
        "Global central bank reported net gold purchases",
        "/goldhub/gold-focus", r"/goldhub/gold-focus/(\d{4})/(\d{2})/central-bank-gold-statistics-[a-z0-9-]+", "tonnes",
    ),
    "WGC_GOLD_ETF_NET_FLOWS": MonthlyRelease(
        "Global physically backed gold ETF net flows",
        "/goldhub/research/etf-flows", r"/goldhub/research/gold-etfs-holdings-and-flows/(\d{4})/(\d{2})", "USD",
    ),
}
_MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
_MONTH = r"\b(" + "|".join(_MONTHS) + r")\b"
_NUMBER = r"(\d+(?:,\d{3})*(?:\.\d+)?)"
_CASH = r"US\$\s*" + _NUMBER + r"\s*(bn|mn|billion|million)\b"
_CB_AMOUNT = re.compile(_NUMBER + r"\s*(?:t\b|tonnes?\b)\s+(?:of\s+)?net\s+(purchases|buying|sales|selling)\b", re.I)
_ETF_SUBJECT = re.compile(r"^Global\s+(?:(?:physically[ -]backed|gold[ -]backed)\s+)?(?:gold\s+)?ETFs\b\s*\d*\s*", re.I)
_ETF_AMOUNT = re.compile(
    r"(?:continued to expand,\s*)?(attracted|adding|added|shed|lost|"
    r"(?:recorded|reported|experienced|registered|saw|posted)\s+(?:net\s+)?(?:outflows?|inflows?)\s+of)"
    r"\s+" + _CASH, re.I,
)


def _page(url: str) -> BeautifulSoup:
    response = throttled_get(url, host_key="world_gold_council", min_interval=0.5, timeout=12)
    response.raise_for_status()
    return BeautifulSoup(response.content, "html.parser")


def _latest_url(series: MonthlyRelease) -> str:
    listing = _page(_HOST + series.index)
    releases: dict[tuple[str, str], list[str]] = {}
    for link in listing.select("main a[href], article a[href]"):
        target = urlsplit(urljoin(_HOST, link["href"]))
        match = re.fullmatch(series.path_pattern, target.path.rstrip("/"))
        if target.scheme == "https" and target.netloc == "www.gold.org" and match:
            releases.setdefault(match.groups(), []).append(_HOST + target.path)
    if not releases:
        raise ValueError("No matching dated release on the publisher's index")
    latest = set(releases[max(releases)])
    if len(latest) != 1:
        raise ValueError("Ambiguous latest release on the publisher's index")
    return latest.pop()


def _dates(soup: BeautifulSoup) -> tuple[date, date]:
    title = soup.find("h1")
    month_name = re.search(_MONTH + r"(?:\s+(\d{4}))?", title.get_text(" ", strip=True) if title else "", re.I)
    if not month_name:
        raise ValueError("Observation month missing from the release title")
    for tag in soup.select("main time, main p, article time, article p, header time, header p"):
        stamp = tag.get_text(" ", strip=True)
        if re.fullmatch(r"\d{1,2} [A-Za-z]+, \d{4}", stamp):
            published = datetime.strptime(stamp, "%d %B, %Y").date()
            month = _MONTHS[month_name[1].lower()]
            year = int(month_name[2]) if month_name[2] else published.year - (month > published.month)
            end = date(year, month, calendar.monthrange(year, month)[1])
            if end > published or published > datetime.now(timezone.utc).date():
                raise ValueError("Observation or publication date is in the future")
            return end, published
    raise ValueError("Publication date missing from the release")


def _value(soup: BeautifulSoup, series: MonthlyRelease, period: date) -> float:
    month = calendar.month_name[period.month].lower()
    period_reference = re.compile(r"\b" + month + r"\b(?:\s+(\d{4}))?", re.I)
    values: set[float] = set()
    for tag in soup.select("main p, article p, main li, article li"):
        paragraph = " ".join(tag.stripped_strings)
        # The first sentence must identify this reporting period and scope.
        sentence = re.split(r"(?<=[.!?])\s+", paragraph, maxsplit=1)[0]
        mentions = list(period_reference.finditer(sentence))
        if (not mentions or any(m[1] and int(m[1]) != period.year for m in mentions)
                or re.search(r"\b(?:last year|previous year|a year earlier)\b", sentence, re.I)):
            continue
        if series.unit == "tonnes":
            if not re.match(r"^(?:Global\s+)?Central banks\b", sentence, re.I):
                continue
            # Bind the amount to the global subject. A later clause can report a
            # single country's purchases in the same unit and month.
            subject = re.match(
                r"^(?:Global )?Central banks (?:continued to (?:accumulate|buy|sell) gold in "
                + month + r",? (?:reporting|recording)|(?:reported|recorded))\s+", sentence, re.I,
            )
            match = _CB_AMOUNT.match(sentence, subject.end()) if subject else None
            if match and (month in subject[0].lower() or re.match(r"\s+(?:in|during|for) " + month + r"\b", sentence[match.end():], re.I)):
                sign = -1 if match[2].lower() in {"sales", "selling"} else 1
                values.add(sign * float(match[1].replace(",", "")))
        else:
            subject = _ETF_SUBJECT.match(sentence)
            match = _ETF_AMOUNT.match(sentence[subject.end():]) if subject else None
            if match and re.match(r"\s+(?:in|during|for)\s+" + month + r"\b", sentence[subject.end() + match.end():], re.I):
                sign = -1 if re.search(r"shed|lost|outflow", match[1], re.I) else 1
                scale = 1e9 if match[3].lower() in {"bn", "billion"} else 1e6
                values.add(sign * float(match[2].replace(",", "")) * scale)
    if len(values) != 1:
        raise ValueError("No unambiguous global monthly net figure in the public release")
    return values.pop()


class PublicSeriesTool(BaseTool):
    background_safe = True
    name = "get_public_series"
    description = (
        "Read the latest dated observation from a public statistical release. "
        "WGC_CENTRAL_BANK_NET_PURCHASES: global reported monthly net official gold purchases (tonnes). "
        "WGC_GOLD_ETF_NET_FLOWS: aggregate global physically backed gold ETF net flows (USD/month). "
        "The latter does not measure daily or single-fund subscriptions. For macro data use get_macro_series, "
        "for trader positioning use get_cot_positions."
    )
    parameters = {
        "type": "object", "properties": {"series_id": {"type": "string", "enum": list(_CATALOG)}},
        "required": ["series_id"],
    }

    def execute(self, **kwargs) -> str:
        series_id = str(kwargs.get("series_id", "")).strip().upper()
        series = _CATALOG.get(series_id)
        if not series:
            return json.dumps({"ok": False, "error": "Unknown public series", "supported": list(_CATALOG)})
        source_url = _HOST + series.index
        try:
            source_url = _latest_url(series)
            release = _page(source_url)
            end, published = _dates(release)
            observed = _value(release, series, end)
        except (requests.RequestException, ValueError) as exc:
            return json.dumps({"ok": False, "source": "world_gold_council", "series_id": series_id,
                               "source_url": source_url, "error": str(exc)})
        return json.dumps({
            "ok": True, "source": "world_gold_council", "source_url": source_url,
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
            "data": {"series_id": series_id, "title": series.title, "unit": series.unit, "frequency": "monthly",
                     "scope": "global", "published_at": published.isoformat(),
                     "observations": [{"date": end.isoformat(), "value": observed}]},
        })
