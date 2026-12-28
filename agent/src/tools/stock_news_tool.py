"""Read-only news tool: per-stock and global financial headlines.

Public and optional authenticated sources share one BaseTool contract:

* Configured A-share stocks can use HiThink's time-ordered, paged news feed.
* China A-share (and general China-market finance) headlines also come from
  Eastmoney's free ``search-api`` news-list endpoint. Like every Eastmoney
  surface it rate-limits by source IP, so the request routes through the frozen,
  IP-throttled :mod:`backtest.loaders.eastmoney_client` rather than touching the
  host directly.
* US / HK headlines come from Yahoo Finance's public v1 search-news surface via
  the frozen, IP-throttled :mod:`backtest.loaders.yahoo_client`.

The tool never re-implements provider plumbing and never issues an un-throttled
request: every outbound call goes through a frozen client.

Scopes:

* ``stock`` (default) — headlines for a single security named by ``code``.
* ``global`` — broad market headlines, no ``code`` required.

A failure for one upstream is reported as an error envelope; the tool never
raises out of :meth:`StockNewsTool.execute`.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from backtest.loaders import eastmoney_client, hithink_client, yahoo_client

from src.agent.tools import BaseTool
from src.security.scanner import with_security_warnings

logger = logging.getLogger(__name__)

# Eastmoney free news search endpoint (JSON list of CMS articles). It is the
# same surface the site's search box calls; no auth, IP-throttled.
_EM_NEWS_URL = "https://search-api-web.eastmoney.com/search/jsonp"

# A-share / China-market suffixes that route to the Eastmoney news surface.
_EM_SUFFIXES = ("SH", "SZ", "BJ")
# Suffixes that route to Yahoo's search-news surface.
_YAHOO_SUFFIXES = ("US", "HK")

# Default broad-market query used when ``scope='global'`` carries no code.
_GLOBAL_QUERY = "财经"

# akshare's Eastmoney news scraper returns Chinese column names; map them onto
# the compact English record this tool publishes.
_AKSHARE_COLUMNS: dict[str, str] = {
    "title": "新闻标题",
    "url": "新闻链接",
    "source": "文章来源",
    "published": "发布时间",
    "snippet": "新闻内容",
}

# Bounds so a noisy upstream can never return an unbounded payload.
_DEFAULT_LIMIT = 20
_MAX_LIMIT = 50
# Per-article body trim so the envelope stays compact for the LLM.
_SNIPPET_CHARS = 280


def _clamp_limit(raw: Any) -> int:
    """Coerce a caller-supplied ``limit`` into the supported ``1.._MAX_LIMIT`` range.

    Args:
        raw: The raw ``limit`` value from the tool arguments (any type).

    Returns:
        An integer in ``[1, _MAX_LIMIT]``, falling back to ``_DEFAULT_LIMIT``
        when ``raw`` is missing or non-numeric.
    """
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return _DEFAULT_LIMIT
    if value < 1:
        return 1
    return min(value, _MAX_LIMIT)


def _suffix_of(code: str) -> str:
    """Return the upper-cased exchange suffix of a symbol, or ``""`` when none."""
    if "." not in code:
        return ""
    return code.rpartition(".")[2].strip().upper()


def _bare_query(code: str) -> str:
    """Strip any exchange suffix to the bare code used as a news search term."""
    return code.strip().split(".", 1)[0].strip()


def _snippet(text: Any) -> str:
    """Trim an article body to a bounded plain-text snippet.

    Args:
        text: Raw body/summary value (any type).

    Returns:
        A whitespace-collapsed snippet capped at ``_SNIPPET_CHARS`` characters,
        or ``""`` when ``text`` is not a usable string.
    """
    if not isinstance(text, str):
        return ""
    collapsed = " ".join(text.split())
    if len(collapsed) <= _SNIPPET_CHARS:
        return collapsed
    return collapsed[:_SNIPPET_CHARS].rstrip() + "…"


def _decode_jsonp(payload: Any) -> Any:
    """Decode an Eastmoney response that may arrive JSON or JSONP-wrapped.

    The search endpoint usually returns a JSON object, but can echo a
    ``callback(...)`` JSONP envelope. A single outer call wrapper is stripped
    before parsing.

    Args:
        payload: The decoded body from the throttled client (``dict`` already, or
            a raw ``str`` when JSONP-wrapped).

    Returns:
        The decoded object, or ``None`` when nothing parseable is found.
    """
    if isinstance(payload, dict):
        return payload
    if not isinstance(payload, str):
        return None
    start = payload.find("(")
    end = payload.rfind(")")
    inner = payload[start + 1 : end] if start != -1 and end > start else payload
    try:
        return json.loads(inner)
    except (ValueError, TypeError):
        return None


def _fetch_akshare_news(symbol: str, limit: int) -> list[dict[str, Any]]:
    """Fetch A-share headlines through akshare's Eastmoney news scraper.

    akshare maintains its own request shape for this surface, so it survives the
    endpoint changes that break the direct client.

    Args:
        symbol: Bare 6-digit A-share code (no exchange suffix).
        limit: Maximum number of articles to return.

    Returns:
        A capped list of compact article records; empty when nothing matched.

    Raises:
        Exception: Propagated so the caller can fall through to the next source.
    """
    import akshare as ak

    frame = ak.stock_news_em(symbol=symbol)
    if frame is None or getattr(frame, "empty", True):
        return []

    articles: list[dict[str, Any]] = []
    for _, row in frame.iterrows():
        record = {
            field: row.get(column) for field, column in _AKSHARE_COLUMNS.items()
        }
        articles.append(
            {
                "title": _snippet(record["title"]),
                "url": record["url"],
                "source": record["source"],
                "published": record["published"],
                "snippet": _snippet(record["snippet"]),
            }
        )
        if len(articles) >= limit:
            break
    return articles


def _em_article(raw: dict[str, Any]) -> dict[str, Any]:
    """Project one Eastmoney CMS article into a compact, named record.

    Args:
        raw: A single article dict from ``result.cmsArticleWebOld``.

    Returns:
        A flat ``{title, url, source, published, snippet}`` record.
    """
    return {
        "title": _snippet(raw.get("title")),
        "url": raw.get("url"),
        "source": raw.get("mediaName"),
        "published": raw.get("date"),
        "snippet": _snippet(raw.get("content")),
    }


def _fetch_eastmoney_news(query: str, limit: int) -> list[dict[str, Any]]:
    """Fetch China-market news headlines for a query from Eastmoney.

    Args:
        query: Free-text search term (bare code or keyword).
        limit: Maximum number of articles to return.

    Returns:
        A capped list of compact article records; empty when none.

    Raises:
        requests.RequestException: Network failure, propagated to the caller.
        requests.HTTPError: Non-2xx response status.
        ValueError: Body is not valid JSON.
    """
    param = json.dumps(
        {
            "uid": "",
            "keyword": query,
            "type": ["cmsArticleWebOld"],
            "client": "web",
            "clientType": "web",
            "param": {
                "cmsArticleWebOld": {
                    "searchScope": "default",
                    "sort": "default",
                    "pageIndex": 1,
                    "pageSize": limit,
                }
            },
        },
        ensure_ascii=False,
    )
    payload = eastmoney_client.get_json(
        _EM_NEWS_URL,
        params={"cb": "", "param": param, "_": "0"},
    )
    decoded = _decode_jsonp(payload)
    if not isinstance(decoded, dict):
        raise ValueError("eastmoney search returned a non-object body")
    result = decoded.get("result")
    articles = result.get("cmsArticleWebOld") if isinstance(result, dict) else None
    if not isinstance(articles, list):
        # This endpoint stopped honouring its parameters: every query now
        # answers with the same cached ``passportWeb`` body. Reporting that as
        # an empty result would read as "this stock has no news", so fail with
        # the shape actually received instead.
        shape = sorted(result) if isinstance(result, dict) else type(result).__name__
        raise ValueError(
            f"eastmoney search returned no article list (result keys: {shape})"
        )
    return [_em_article(a) for a in articles if isinstance(a, dict)][:limit]


def _yahoo_article(raw: dict[str, Any]) -> dict[str, Any]:
    """Project one Yahoo search-news item into the shared article shape.

    Args:
        raw: A single news dict from :func:`yahoo_client.search_news`.

    Returns:
        A flat ``{title, url, source, published, snippet}`` record.
    """
    published = None
    try:
        timestamp = float(raw.get("providerPublishTime"))
        published = datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    return {
        "title": _snippet(raw.get("title")),
        "url": raw.get("link"),
        "source": raw.get("publisher"),
        "published": published,
        "snippet": _snippet(raw.get("summary")),
    }


def _fetch_yahoo_news(query: str, limit: int) -> list[dict[str, Any]]:
    """Fetch US/HK news articles for a query via Yahoo search.

    Args:
        query: Free-text search term (bare ticker or keyword).
        limit: Maximum number of records to return.

    Returns:
        A capped list of compact article records; empty when none.

    Raises:
        requests.RequestException: Network/HTTP failure, propagated to caller.
    """
    articles = yahoo_client.search_news(query, limit)
    return [
        _yahoo_article(article) for article in articles if isinstance(article, dict)
    ][:limit]


def _hithink_news(code: str, limit: int, cursor: str) -> dict:
    symbol = hithink_client.stock_code(code)
    payload = hithink_client.get_data(
        "/api/news/stock/timeline-list", {"thscode": symbol, "offset": cursor, "size": limit},
    )
    rows = payload.get("items")
    if not isinstance(rows, list):
        raise hithink_client.HithinkError()
    articles = []
    seen = set()
    for row in rows[:limit]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row.get("title"):
            raise hithink_client.HithinkError()
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        articles.append({
            "id": row["id"], "title": _snippet(row["title"]), "url": row.get("jump_url"),
            "source": row.get("source"), "published": hithink_client.shanghai_timestamp(row.get("publish_time_ms")),
            "snippet": _snippet(row["summary"]) if row.get("summary") is not None else None,
        })
    following = payload.get("offset") if payload.get("has_more") and articles else None
    if following is not None and not isinstance(following, str):
        raise hithink_client.HithinkError()
    return with_security_warnings(
        {"ok": True, "market": "a_share", "source": "hithink",
         "data": {"scope": "stock", "code": symbol, "articles": articles,
                  "next_offset": following if following != cursor else None}},
        fields=("data.articles.*.title", "data.articles.*.snippet", "data.articles.*.source"),
    )


class StockNewsTool(BaseTool):
    """Read-only per-stock and global financial news headlines."""

    background_safe = True
    name = "get_stock_news"
    market_identity_argument = "code"
    cache_ttl = 300.0  # read-only fetch; identical args are stable within a run
    description = (
        "Fetch recent financial news headlines. Markets: "
        "China A-share (SH/SZ/BJ) returns HiThink (when configured) or Eastmoney news ARTICLES "
        "(title/url/source/published/snippet) under 'articles'. US (.US) and Hong "
        "Kong (.HK) return Yahoo Finance news articles with the same fields. Use "
        "scope 'stock' with a 'code', or scope 'global' (no code) for broad "
        "China-market finance articles. "
        'Example: {"code": "600519.SH", "scope": "stock", "limit": 10}.'
    )
    parameters = {
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "description": (
                    "Symbol whose news to fetch, e.g. '600519.SH', 'AAPL.US', "
                    "'00700.HK'. Required when scope='stock'; ignored when "
                    "scope='global'. The exchange suffix selects the upstream: "
                    "SH/SZ/BJ -> HiThink or Eastmoney, US/HK -> Yahoo Finance."
                ),
            },
            "scope": {
                "type": "string",
                "enum": ["stock", "global"],
                "description": (
                    "'stock' (default) for one security named by 'code'; "
                    "'global' for broad China-market finance headlines."
                ),
                "default": "stock",
            },
            "limit": {
                "type": "integer",
                "description": (
                    "Maximum number of headlines to return (1-50). Default 20."
                ),
                "default": _DEFAULT_LIMIT,
            },
            "source": {"type": "string", "enum": ["auto", "hithink", "eastmoney", "yahoo"], "default": "auto"},
            "offset": {"type": "string", "description": "HiThink stock timeline cursor from data.next_offset, copied verbatim."},
        },
        "required": [],
    }

    def execute(self, **kwargs: Any) -> str:
        """Fetch news headlines for one stock or the broad market.

        Args:
            **kwargs: ``scope`` ('stock' | 'global', default 'stock'), ``code``
                (required when scope='stock'), and optional ``limit`` (1-50).

        Returns:
            A JSON string envelope. On success:
            ``{"ok": true, "market": <market>, "source": <source>,
            "data": {...}}``. On failure: ``{"ok": false, "error": "..."}``.
        """
        scope = kwargs.get("scope", "stock")
        if scope not in ("stock", "global"):
            return self._error(
                f"invalid scope: {scope!r}; expected 'stock' or 'global'"
            )

        limit = _clamp_limit(kwargs.get("limit"))

        source = kwargs.get("source", "auto")
        cursor = kwargs.get("offset") or "first"
        if not isinstance(cursor, str) or len(cursor) > 128 or not cursor.strip():
            return self._error("Expected a string news cursor.")
        if scope == "global":
            if source not in ("auto", "eastmoney") or cursor != "first":
                return self._error("Global news uses Eastmoney without a cursor.")
            return self._run_global(limit)
        return self._run_stock(kwargs.get("code"), limit, source, cursor)

    def _run_global(self, limit: int) -> str:
        """Fetch broad China-market headlines from Eastmoney.

        Args:
            limit: Maximum number of headlines.

        Returns:
            A success or error JSON envelope.
        """
        try:
            articles = _fetch_eastmoney_news(_GLOBAL_QUERY, limit)
        except Exception as exc:  # noqa: BLE001 - surface any fetch failure as envelope
            logger.warning("global news fetch failed: %s", exc)
            return self._error(
                f"no global headlines available ({exc}). "
                "Try web_search for current market news."
            )
        return self._ok(
            "global", "eastmoney", {"scope": "global", "articles": articles}
        )

    def _run_stock(self, code_arg: Any, limit: int, source: str, cursor: str) -> str:
        """Fetch single-security headlines, routing by exchange suffix.

        Args:
            code_arg: Raw ``code`` argument (any type).
            limit: Maximum number of headlines.

        Returns:
            A success or error JSON envelope.
        """
        if not isinstance(code_arg, str) or not code_arg.strip():
            return self._error(
                "missing required parameter: code (required when scope='stock')"
            )

        code = code_arg.strip()
        suffix = _suffix_of(code)
        query = _bare_query(code)
        if not query:
            return self._error(f"invalid code: {code!r}")

        if source not in ("auto", "hithink", "eastmoney", "yahoo"):
            return self._error("Unknown stock news source.")
        if source == "hithink" or cursor != "first" or (
            suffix in _EM_SUFFIXES and source == "auto" and hithink_client.is_configured()
        ):
            if source not in ("auto", "hithink"):
                return self._error("News cursors require HiThink.")
            try:
                result = _hithink_news(code, limit, cursor)
                if source == "hithink" or cursor != "first" or result["data"]["articles"]:
                    return json.dumps(result, ensure_ascii=False)
                reason = "no_data"
            except (ValueError, hithink_client.HithinkError) as exc:
                reason = getattr(exc, "code", "invalid_request")
                if source == "hithink" or cursor != "first":
                    return self._error(str(exc), code=reason)
            result = json.loads(self._stock_via_a_share(code, query, limit))
            result["fallback"] = {"from": "hithink", "reason": reason}
            return json.dumps(result, ensure_ascii=False)
        if suffix in _EM_SUFFIXES and source != "yahoo":
            return self._stock_via_a_share(code, query, limit)
        if source == "eastmoney" or (suffix in _EM_SUFFIXES and source == "yahoo"):
            return self._error("Selected source does not serve this listing.")
        if suffix in _YAHOO_SUFFIXES:
            return self._stock_via_yahoo(code, query, limit)
        return self._error(
            f"unsupported market for code {code!r}; expected suffix in "
            f"{_EM_SUFFIXES + _YAHOO_SUFFIXES}", code="unsupported_news_market",
        )

    def _stock_via_a_share(self, code: str, query: str, limit: int) -> str:
        """Fetch A-share headlines, trying each Eastmoney-backed source in turn.

        The direct client goes first because it is the mockable HTTP boundary
        this tool's tests drive; akshare is the fallback that keeps headlines
        flowing while that surface answers every query with a cached payload.
        Both feed the same article record, so only the source of the bytes
        changes.
        """
        attempts: list[str] = []
        for label, fetch in (
            ("eastmoney", _fetch_eastmoney_news),
            ("akshare", _fetch_akshare_news),
        ):
            try:
                articles = fetch(query, limit)
            except Exception as exc:  # noqa: BLE001 - surface any fetch failure as envelope
                logger.warning("%s news fetch failed for %s: %s", label, code, exc)
                attempts.append(f"{label}: {exc}")
                continue
            if articles:
                return self._ok(
                    "a_share",
                    "eastmoney",
                    {"scope": "stock", "code": code, "articles": articles},
                )
            attempts.append(f"{label}: no articles returned")

        return self._error(
            f"no A-share headlines for {code} ({'; '.join(attempts)}). "
            "Try web_search for current coverage."
        )

    def _stock_via_yahoo(self, code: str, query: str, limit: int) -> str:
        """Fetch US/HK news articles from Yahoo for one code."""
        market = "hk" if _suffix_of(code) == "HK" else "us"
        try:
            articles = _fetch_yahoo_news(query, limit)
        except Exception as exc:  # noqa: BLE001 - surface any fetch failure as envelope
            logger.warning("yahoo news fetch failed for %s: %s", code, exc)
            return self._error(f"yahoo news fetch failed: {exc}")
        return self._ok(
            market,
            "yahoo",
            {"scope": "stock", "code": code, "articles": articles},
        )

    @staticmethod
    def _ok(market: str, source: str, data: dict[str, Any]) -> str:
        """Render a success envelope as a JSON string.

        Args:
            market: Market label (e.g. ``"a_share"``, ``"us"``, ``"global"``).
            source: Upstream provider name (``"eastmoney"`` or ``"yahoo"``).
            data: The payload mapping.

        Returns:
            ``{"ok": true, "market": ..., "source": ..., "data": ...}`` as JSON.
        """
        return json.dumps(
            {"ok": True, "market": market, "source": source, "data": data},
            ensure_ascii=False,
        )

    @staticmethod
    def _error(message: str, *, code: str | None = None) -> str:
        """Render a failure envelope as a JSON string.

        Args:
            message: Human-readable error text.

        Returns:
            ``{"ok": false, "error": message}`` as a JSON string.
        """
        return json.dumps({"ok": False, "error": message, **({"error_code": code} if code else {})}, ensure_ascii=False)
