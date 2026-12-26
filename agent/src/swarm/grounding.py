"""Pre-fetch market data for symbols mentioned in a swarm's user_vars.

Recognize explicit listings, contracts and pairs in the task, and bare equity
tickers only in a target/ticker context. Fetch a frozen recent OHLCV window
through the same per-symbol fallback chain as the agent's market-data tool.
Ambiguous prose and missing data do not establish a tradable instrument.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import date, timedelta
from typing import Iterable

from src.config.accessor import get_env_config
from src.swarm.market_evidence import verified_source

logger = logging.getLogger(__name__)


def _is_finite(value: object) -> bool:
    """Return True when *value* is a finite number (not NaN, not inf)."""
    return isinstance(value, (int, float)) and math.isfinite(value)


# Window of OHLCV bars to fetch per symbol. 30 calendar days yields
# roughly 21 US trading days — enough for a "recent" view without
# bloating the worker prompt.
DEFAULT_WINDOW_DAYS = 30
DEFAULT_MAX_SYMBOLS = 8
MAX_SYMBOLS_ENV = "SWARM_GROUNDING_MAX_SYMBOLS"

# How many of the most-recent rows to render in the worker prompt.
# The full window is still used to compute the min/max line; the table
# is truncated for readability.
PROMPT_TABLE_TAIL = 5

# Symbol patterns understood by the bundled loaders. Anchored on word
# boundaries so substrings of longer text don't trigger.
_EXPLICIT_SYMBOL = re.compile(
    r"(?<![a-zA-Z0-9_./=-])(?:"
    r"\^[A-Z0-9][A-Z0-9.-]*[A-Z0-9]|[A-Z0-9]+=[FX]|"
    r"[A-Z0-9&-]+(?:\.[A-Z0-9&-]+)*\.[A-Z]{1,3}|"
    r"[A-Z0-9]{2,15}[-/](?:USDT|USDC|USD|BTC|ETH)|[A-Z]{3}/[A-Z]{3}"
    r")(?![a-zA-Z0-9_]|\.[a-zA-Z0-9])"
)

_BARE_US_TICKER_PATTERN = re.compile(r"(?<![a-zA-Z0-9_./=-])[A-Z]{2,5}(?![a-zA-Z0-9_=/-]|\.[a-zA-Z0-9])")
_TICKER_CONTEXT = re.compile(
    r"(?:\$|\b(?:ticker|symbol|stock|shares of|long(?: on)?|short(?: on)?|"
    r"analy[sz]e|research|evaluate|versus|vs\.?)\s*[:=]?\s*|"
    r"(?:股票代码|美股|个股|做多|做空)\s*)$", re.I,
)


# All-caps tokens that show up in finance prompts but must never be promoted
# to a .US symbol — either not tickers at all, or colliding with unrelated
# listed products (CEO and MSCI are both real Yahoo symbols).
_BARE_TICKER_STOPWORDS = frozenset({
    # geography / venues / index & data providers
    "US", "USA", "UK", "EU", "HK", "CN", "JP", "NYSE", "AMEX", "SSE", "SZSE",
    "HKEX", "TSX", "TSXV", "SPX", "NDX", "DJI", "DJIA", "HSI", "CSI", "FTSE", "MSCI", "VIX",
    # instruments / structures
    "ETF", "ETN", "ADR", "IPO", "REIT", "BOND", "SWAP", "PERP",
    # macro / institutions
    "FED", "FOMC", "SEC", "IMF", "GDP", "CPI", "PPI", "PMI", "PCE", "OPEC",
    "YOY", "QOQ", "MOM", "YTD", "EOD",
    # metrics / indicators
    "PE", "PB", "PS", "EPS", "ROE", "ROA", "ROI", "EBIT", "EV", "DCF",
    "CAGR", "IRR", "NAV", "AUM", "ATH", "ATL", "RSI", "MACD", "EMA", "SMA",
    "KDJ", "BOLL", "OHLC", "ADV", "PNL",
    # currencies / crypto traded under other loaders
    "USD", "EUR", "JPY", "GBP", "CNY", "CNH", "RMB", "KRW", "INR", "AUD",
    "CAD", "CHF", "FX", "BTC", "ETH", "SOL", "XRP", "BNB", "ADA", "DOGE",
    "USDT", "USDC", "DEFI", "NFT", "DAO", "XAU", "XAG", "XPT", "XPD",
    "TIPS", "DXY", "COT", "COMEX", "CME", "CFTC", "WGC", "FRED", "CBOT", "NYMEX",
    # trading verbs / order words
    "BUY", "SELL", "HOLD", "LONG", "SHORT", "CALL", "PUT", "STOP", "LIMIT",
    "TP", "SL", "DCA",
    # tech / prose acronyms
    "AI", "ML", "LLM", "API", "JSON", "CSV", "PDF", "URL", "HTML", "CEO",
    "CFO", "CTO", "COO", "CIO", "VP", "OK", "FAQ", "ASAP", "AM", "PM",
    "EST", "PST", "UTC", "GMT",
})


def extract_symbols_from_user_vars(user_vars: dict[str, str]) -> list[str]:
    """Return the deduplicated list of symbols mentioned anywhere in *user_vars*.

    Explicit suffixed symbols come first (in first-occurrence order),
    followed by guarded bare-ticker promotions (``NVDA`` → ``NVDA.US``),
    so explicit symbols always win the grounding cap. See the module
    docstring for the promotion guards.
    """
    explicit: dict[str, None] = {}  # ordered set
    promoted: dict[str, None] = {}
    for value in user_vars.values():
        if not isinstance(value, str):
            continue
        for match in _EXPLICIT_SYMBOL.finditer(value):
            explicit.setdefault(match.group(), None)
        # Preserve offsets when masking: the prefix is evidence of how the
        # token was introduced in the original prompt.
        remainder = _EXPLICIT_SYMBOL.sub(lambda m: " " * len(m.group()), value)
        for match in _BARE_US_TICKER_PATTERN.finditer(remainder):
            token = match.group()
            if token in _BARE_TICKER_STOPWORDS:
                continue
            prefix = value[:match.start()]
            if not prefix.strip() or _TICKER_CONTEXT.search(prefix):
                promoted.setdefault(f"{token}.US", None)
    return list(explicit) + [s for s in promoted if s not in explicit]


def max_grounding_symbols() -> int:
    """Return the configured cap for symbols fetched into worker prompts."""
    value = get_env_config().swarm.swarm_grounding_max_symbols
    return max(1, value)


def fetch_grounding_data(
    symbols: Iterable[str],
    *,
    window_days: int = DEFAULT_WINDOW_DAYS,
    today: date | None = None,
) -> dict[str, list[dict]]:
    """Fetch OHLCV for *symbols* and return a code -> list-of-bars mapping.

    Each bar is a plain dict with ``trade_date`` (ISO string), ``open``,
    ``high``, ``low``, ``close``, ``volume``. Symbols that fail to
    resolve are simply omitted from the result with a logged warning.

    Args:
        symbols: Iterable of suffixed symbols (``NVDA.US`` etc.).
        window_days: Calendar-day lookback. Defaults to
            :data:`DEFAULT_WINDOW_DAYS`.
        today: Override the upper bound (mainly for tests). Defaults to
            ``date.today()``.

    Returns:
        Dict keyed by the *original* symbol string with the bars list as
        value. Empty if no symbols resolve.
    """
    symbols_list = list(symbols)
    if not symbols_list:
        return {}

    end = today or date.today()
    start = end - timedelta(days=window_days)
    start_str = start.isoformat()
    end_str = end.isoformat()

    from src.market_data import fetch_market_data

    out: dict[str, list[dict]] = {}
    try:
        data = fetch_market_data(
            codes=symbols_list, start_date=start_str, end_date=end_str,
            source="auto", max_rows=0, include_provenance=True,
        )
    except Exception as exc:  # A prefetch failure must not prevent research.
        logger.warning("grounding: market data unavailable: %s", exc)
        return out
    for code in symbols_list:
        provenance = data.get("_provenance", {}).get(code)
        if not verified_source(provenance, code):
            continue
        rows = []
        for row in data.get(code, []):
            stamp = row.get("trade_date") or row.get("index")
            if isinstance(stamp, str) and _is_finite(row.get("close")):
                rows.append({**row, "trade_date": stamp})
        if rows:
            out[code] = rows
    return out


def format_grounding_block(grounding: dict[str, list[dict]]) -> str:
    """Render *grounding* as a markdown block ready to splice into a prompt.

    Returns the empty string if no symbol has any data — callers can use
    that as a falsy guard so the section is omitted entirely instead of
    rendering an empty heading.
    """
    if not grounding:
        return ""

    sections: list[str] = []
    for code, rows in grounding.items():
        if not rows:
            continue
        first_date = rows[0]["trade_date"][:10]
        last_date = rows[-1]["trade_date"][:10]
        closes = [row["close"] for row in rows if _is_finite(row["close"])]
        if not closes:
            continue
        window_low = min(closes)
        window_high = max(closes)
        last_close = closes[-1]
        # Find the last row with a finite close so the "Latest close" label
        # pairs the price with its correct date, not the final bar's date
        # (which may have a NaN close in the halted-stock case).
        last_finite_row = next(
            (r for r in reversed(rows) if _is_finite(r["close"])), rows[-1]
        )
        last_close_date = last_finite_row["trade_date"][:10]

        lines = [
            f"### {code}  (window {first_date} → {last_date})",
            "",
            "| Date | Close | Volume |",
            "| --- | ---: | ---: |",
        ]
        for row in rows[-PROMPT_TABLE_TAIL:]:
            vol = row.get("volume")
            vol_str = f"{int(vol):,}" if _is_finite(vol) else "—"
            close_str = f"{row['close']:.2f}" if _is_finite(row["close"]) else "—"
            lines.append(f"| {row['trade_date'][:10]} | {close_str} | {vol_str} |")
        lines.append("")
        lines.append(
            f"**Latest close:** {last_close:.2f} ({last_close_date})  "
            f"**Window range:** {window_low:.2f} – {window_high:.2f}"
        )
        sections.append("\n".join(lines))

    if not sections:
        return ""

    header = (
        "## Ground Truth — Recent Market Data\n\n"
        "**These are the authoritative current prices for this run.** Do NOT "
        "cite prices, valuations, multiples, or returns from your training "
        "data — markets have moved. If you need a price outside this window, "
        "call `get_market_data` for the relevant range. When you state a "
        "price, cite the date from this table."
    )
    return header + "\n\n" + "\n\n".join(sections)
