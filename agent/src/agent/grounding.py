"""Run-scoped identity and numeric evidence gates for the main agent loop.

The language model remains responsible for research and explanation, but three
facts are structural rather than advisory:

* a market-data consumer may only use an identity that was locked before the
  current assistant tool-call batch started;
* a final price claim may not contradict the full, untruncated tool result; and
* a figure may not be attached to an instrument that no tool call in this run
  ever passed in or returned.

Those are the mechanically decidable parts of the agent's output principles.
The rest of that contract — "state the as-of", "analysis, not advice", "refuse
out loud" — stays in the system prompt on purpose: see ``_validate_price_claims``
and the module tests for why a regex gate on them rejects correct answers.

This module deliberately contains no provider or tool-registry dependencies so
its state machine and final-answer checks remain deterministic and testable.
"""

from __future__ import annotations

import ast
import csv
import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP, localcontext
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from src.market_data import FIAT_CODES, canonical_fx_pair
from src.instrument_query import TREASURY_TENORS as _TREASURY_TENORS, exact_candidate_match, matches_instrument_kind, qualified_symbol
from src.market_observations import observed_rows, receipt_bars
from src.agent.daily_move import named_indices, render_daily_moves, requested_daily_move
from src.agent.deal_terms import reported_deal_prices, separate_deal_prices
from src.agent.team_excerpt import team_decision_excerpt
from src.agent.source_access import RequestedPages, without_urls

from src.agent.resolution_context import (
    IdentityConstraint,
    ResolutionContext,
    candidate_market,
)


GROUNDING_ARTIFACT = "grounding_evidence.json"

_RESOLVER_TOOL = "search_symbol"

# Tools whose successful completion can ground backtest/analysis metric claims
# (#1336). Success alone is not authority: only results that actually carried
# metric output (parsed from the result or its run-dir artifacts) raise
# ``analysis_claim_unavailable``. A deduplicated ("skipped") call is never a
# completion.
_ANALYSIS_TOOLS = frozenset(
    {"backtest", "factor_analysis", "run_shadow_backtest", "quantlib_call"}
)
# Tools whose run produces the equity/regime windows behind a categorical
# "all N-month windows were profitable" statement.
_ANALYSIS_WINDOW_TOOLS = frozenset({"backtest", "run_shadow_backtest"})
_PRIVATE_COMPANY_SKILL_NAMES = {
    "private-company",
    "private-company-analysis",
    "private-company-research",
    "private_company",
    "private_company_analysis",
    "private_company_research",
}
_SYMBOL_ARGUMENT_KEYS = {
    "code",
    "codes",
    "symbol",
    "symbols",
    "ticker",
    "tickers",
    "underlying",
    "underlyings",
}
# Workflow selection must not race an in-flight resolution or proceed on
# contradicted identity. It may proceed once the resolver has answered — and
# ``ambiguous`` is an answer: a screening request ("推荐低价高增长股票") resolves to
# many candidates by design. Requiring a locked identity there stalls every
# discovery task before it can load a screening skill, which is #955.
_RESOLUTION_INCOMPLETE_STATUSES = {"unresolved", "conflicting", "invalidated"}
# Bounded read-only recovery (#1081): a missing instrument identity or price
# evidence is often recoverable deterministically, so the loop should keep
# driving the original task through `search_symbol` and `get_market_data`
# instead of handing the user a terminal "confirm and continue" fallback.
# These budgets are separate from the rejected-draft count so real recovery
# progress is never cut off at the three-draft retry cap.
MAX_GROUNDING_RECOVERY_ROUNDS = 6
MAX_SYMBOL_RESOLUTION_ATTEMPTS = 2
MAX_PRICE_EVIDENCE_ATTEMPTS = 3
_PRICE_FIELDS = {"open", "high", "low", "close", "adj_close", "price"}
_TIMESTAMP_FIELDS = ("trade_date", "date", "datetime", "timestamp", "time", "index")
_MAX_GENERIC_EVIDENCE = 2_000
_MAX_TRACKED_SYMBOLS = 5_000

# CSV columns (case-insensitive) accepted from OHLC files the run wrote via
# bash+yfinance, and their canonical price-field names. Everything else in the
# file (Volume, Adj Close, etc.) is deliberately ignored so the contradiction
# check does not gain values it would be willing to accept.
_CSV_PRICE_COLUMNS = {
    "open": "open",
    "high": "high",
    "low": "low",
    "close": "close",
    "price": "price",
}
_CSV_DATE_COLUMNS = {"date", "datetime", "trade_date", "timestamp", "index"}
# Filename -> symbol mapping for run-dir CSVs. The bash workaround writes each
# series with a filesystem-safe stem: ``BYN_V.csv`` for ``BYN.V``, ``PDI_TO.csv``
# for ``PDI.TO``, ``GC_F.csv`` for ``GC=F``.
_CSV_FILENAME_SUFFIX_MAP = (
    ("_V", ".V"),
    ("_TO", ".TO"),
    ("_F", "=F"),
    # A US name is written ``INTC_US.csv`` by the same workaround, and
    # ``.US`` is the venue suffix the rest of the project resolves on. Without
    # this row the CSV was ingested as no evidence at all, so every price the
    # run had actually fetched came back "numeric_claim_unavailable".
    ("_US", ".US"),
)

# Only ``get_market_data`` returns bars whose columns are already the canonical
# OHLC field names. Every other market-sensitive tool nests its quote somewhere,
# and ``_ingest_generic_numeric`` stores that JSON path verbatim — "data.last",
# "quote[0].close_price". Without this map those observations never reach the
# final-answer check, so a price the run genuinely retrieved is rejected as
# "no matching observed tool evidence": measured against the live validator, an
# answer quoting a ``get_stock_profile`` price failed with
# ``numeric_claim_unavailable`` while the identical claim backed by
# ``get_market_data`` passed. Only unambiguous quote fields are mapped; ratios,
# volumes, strikes, and analyst targets stay out so the contradiction check does
# not gain a wider set of values it is willing to accept.
_GENERIC_PRICE_FIELD_ALIASES = {
    "open": "open",
    "open_price": "open",
    "openprice": "open",
    "开盘": "open",
    "开盘价": "open",
    "high": "high",
    "high_price": "high",
    "最高": "high",
    "最高价": "high",
    "low": "low",
    "low_price": "low",
    "最低": "low",
    "最低价": "low",
    "close": "close",
    "close_price": "close",
    "closeprice": "close",
    "prev_close": "close",
    "pre_close": "close",
    "preclose": "close",
    "previous_close": "close",
    # Tencent's real-time quote names the previous close ``last_close``; without
    # this row that field could never back a claim even though the run fetched it.
    "last_close": "close",
    "latest_close": "close",
    "收盘": "close",
    "收盘价": "close",
    "昨收": "close",
    "adj_close": "adj_close",
    "adjclose": "adj_close",
    "adjusted_close": "adj_close",
    "price": "price",
    "last": "price",
    "last_price": "price",
    "lastprice": "price",
    "latest_price": "price",
    "current_price": "price",
    "market_price": "price",
    "settle": "price",
    "settlement": "price",
    "settle_price": "price",
    "vwap": "price",
    "现价": "price",
    "最新价": "price",
}

# Project-style canonical symbols. A bare model-generated ticker is still
# checked when it appears under a symbol argument key, but it is not accepted
# as user-provided identity because it lacks venue information.
#
# A joined crypto pair (``BTCUSDT``, ``ETHUSDT`` …) is recognized alongside
# the dashed/slashed form so a user message like ``Get BTCUSDT spot price``
# seeds an asserted identity and the asserted-symbol conflict check at
# ``_ingest_resolution`` runs against it. The base is restricted to alpha
# so a numeric prefix cannot masquerade as a joined pair, and the suffix
# list is the unambiguous stablecoin set (``USDT`` / ``USDC`` / ``BUSD`` /
# ``TUSD``) — ``USD`` is excluded because too many non-crypto strings end
# in those three letters and over-matching would lock the wrong identity.
_JOINED_CRYPTO_QUOTE_SUFFIXES = ("USDT", "USDC", "BUSD", "TUSD")
# A dashed / slashed pair is crypto when its quote leg is unambiguously a
# crypto quote asset, or when a USD quote sits on one of these bases. Both
# sets MUST agree with ``_CRYPTO_QUOTE_ASSETS`` / ``_CRYPTO_USD_BASES`` in
# ``src.tools.symbol_search_tool`` — that module is the resolver, and a venue
# inferred here that disagrees with the identity it locks is a contradictory
# identity, which outranks every later lock and blocks all market tools. The
# tool imports this module, so the sets are duplicated rather than imported;
# ``test_crypto_pair_tables_match_the_resolver`` fails if they drift. ``USD``
# is the one quote the resolver accepts that is NOT unambiguous, so it is
# excluded here and decided by the base whitelist below instead.
_CRYPTO_QUOTE_ASSETS = frozenset(
    {"USDT", "USDC", "BUSD", "TUSD", "FDUSD", "BTC", "ETH", "BNB"}
)
_CRYPTO_USD_BASES = frozenset(
    {
        "BTC", "ETH", "BNB", "SOL", "ADA", "XRP", "DOGE", "TRX", "DOT",
        "MATIC", "AVAX", "LINK", "LTC", "BCH", "ETC", "XLM", "ATOM",
        "FIL", "APT", "NEAR", "ALGO", "SAND", "MANA", "AXS", "XAUT",
        "PAXG",
    }
)
# Spot precious metals quoted in USD collide with the TUSD suffix: XPTUSD is
# XPT + USD (platinum), but stripping "TUSD" leaves the alpha base "XP" and
# folds it to XP-TUSD — a crypto pair that does not exist, and the same class
# of misresolution the USD exclusion above exists to prevent. XAU/XAG/XPD do
# not collide today; they are listed together because they are the same kind
# of symbol and a future suffix would collide with them the same way.
_METAL_USD_PAIR_RE = re.compile(r"^(?:XAU|XAG|XPT|XPD)USD$", re.IGNORECASE)
_JOINED_CRYPTO_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Z]{2,15}(?:" + "|".join(_JOINED_CRYPTO_QUOTE_SUFFIXES) + r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_CANONICAL_SYMBOL_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"\d{3,6}\.(?:SH|SZ|BJ|SS|HK|KS|KQ)|"
    # Futu writes the venue as a PREFIX (HK.00700 / SH.600519 / US.AAPL). The
    # suffix branch above cannot see it, so a user who pasted a connector code
    # got no identity lock at all and every market tool answered
    # identity_required. Handled for the whole prefix set, not just HK: the
    # connector emits all four, and one venue's fix leaves the same hole open
    # in the next.
    r"(?:HK|SH|SZ|BJ|SS)\.\d{3,6}|"
    # Case-SENSITIVE (the connector writes it uppercase): a case-folded
    # match turns any "…/us.reuters/…" host inside a source URL into the
    # symbol REUTERS.US and fails the answer for an unsourced figure.
    r"(?-i:US\.[A-Z][A-Z0-9&-]{0,19})|"
    r"[A-Z][A-Z0-9&.-]{0,19}\.(?:US|NS|BO|FX|TO|V)|"
    r"[A-Z0-9]{2,15}(?:-|/)(?:USDT|USDC|USD|BTC|ETH)|"
    r"[A-Z]{2,15}(?:" + "|".join(_JOINED_CRYPTO_QUOTE_SUFFIXES) + r")|"
    r"\^[A-Z0-9&.\-]{1,20}|"
    r"[A-Z0-9]{2,15}=[FX]"
    r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_ACTIONABLE_MARKET_RE = re.compile(
    r"(?:\bbuy\b|\bsell\b|\bentry\b|\btarget price\b|\bcurrent price\b|"
    r"\blatest price\b|\bprice of\b|\btrade\b|"
    r"\bvaluation of\b|\bwhat (?:is|are) .{1,80} worth\b|"
    r"\bis .{1,80} (?:listed|publicly traded)\b|"
    r"买入|卖出|入场|目标价|现价|最新价|股价|交易价格|估值|值多少钱|"
    r".{1,40}(?:是否|有没有|已经|已)(?:在.{0,20})?上市)",
    re.IGNORECASE,
)
_PRIVATE_ASSERTION_RE = re.compile(
    r"(?:\b(?:is|remains|still)\s+(?:an?\s+)?(?:private company|privately held)\b|"
    r"\bnot publicly traded\b|\bunlisted company\b|"
    r"(?:是|仍是|属于)(?:一家)?(?:私人|私营|非上市)公司|未上市|没有上市)",
    re.IGNORECASE,
)
# The bare verbs below are present tense only, which is not how an answer
# actually states an observed price: "closed at 412.35" and "last traded at
# 412.35" are the ordinary spellings and neither matches \bclose\b or
# \btrade\b. Chinese 收盘 / 现价 match, so the gate was strictly leakier in
# English than in Chinese — a fabricated USD price in the most natural
# phrasing walked straight through while its Chinese translation was caught.
# The past-tense forms are required to be followed by "at" so that reporting
# volume ("traded 1.2M shares") or a corporate event ("the deal closed at a
# 30% premium" — a percentage, already masked) is not read as a quote.
_PRICE_VERB_PAST_RE = r"\b(?:closed|opened|traded|quoted|priced|settled|fixed)\s+at\b"
_REPORTED_CLOSE_RE = re.compile(
    r"(?:收盘|收报|昨收|前收|\bclos(?:e|ed|ing)\b)[^\d。；;]{0,24}\d"
    r"|\d\s*(?:元|CNY)?\s*(?:为|是|为当日|was the)\s*(?:收盘|closing price|close\b)",
    re.I,
)
_PRICE_CONTEXT_RE = re.compile(
    r"(?:\b(?:opening|open|high|low|closing|close|price|quote)\b|"
    + _PRICE_VERB_PAST_RE + r"|"
    r"\b(?:entry|buy|target|support|resistance)\s+(?:price|level)\b|"
    r"开盘价?|最高价?|最低价?|收盘价?|买入价|入场价|目标价|支撑位?|阻力位?|"
    # Chinese had the mirror-image gap: these four are as ordinary as 收盘价
    # and none of them matched, so a fabricated 成交价 / 股价 walked through
    # exactly the way "closed at" did in English.
    r"成交价|最新价|股价|收报|"
    r"现价|报价|价格|价位)",
    re.IGNORECASE,
)
# "99999 美元（10-30 低点）" is an explicit quoted extreme even without the
# word 价格. Require an actual currency amount, so "RSI 低点 20" does not
# become a price claim merely because it uses the same extremum vocabulary.
_EXPLICIT_CURRENCY_AMOUNT = (
    r"(?:[$¥￥€£]\s*\d[\d,]*(?:\.\d+)?|"
    r"\d[\d,]*(?:\.\d+)?\s*(?:美元|港元|欧元|日元|人民币|元|美金|"
    r"\b(?:USD|HKD|EUR|JPY|CNY|CAD|GBP|AUD|NZD)\b))"
)
_PRICE_EXTREMUM_CONTEXT_RE = re.compile(
    r"(?:高点|低点)\s*(?:为|是|在|报|约|达到|[:：])?\s*" + _EXPLICIT_CURRENCY_AMOUNT
    + r"|" + _EXPLICIT_CURRENCY_AMOUNT + r"\s*[(（]?\s*"
    r"(?:(?:(?:19|20)\d{2}[-/])?(?:0?[1-9]|1[0-2])[-/](?:0?[1-9]|[12]\d|3[01])\s*)?"
    r"(?:高点|低点)",
    re.IGNORECASE,
)
_ANALYSIS_METRIC_RE = re.compile(
    r"(?:\breturn vol(?:atility)?\b|\bmax(?: |\.)?drawdown\b|\bmaxdd\b|"
    r"\bsharpe(?: ratio)?\b|\bwin rate\b|\bhit rate\b|"
    r"\bprob(?:ability)?\.?\s+of\b|\bvolatility\b|\bdrawdown\b|"
    r"\bannualiz\w*\b|\bwindow(?:s)?\b|\bregime(?:s)?\b|"
    r"\b(?:annual|cumulative|total)\s+return\b|"
    r"夏普|回撤|波动率|胜率|命中率|概率|年化|回测|窗口|收益(?:率)?|回报(?:率)?)",
    re.IGNORECASE,
)
# Phrases that indicate a figure is attributed to an external source rather
# than model memory (paper restatement, #1338 review). Attributing a number
# to a named source is the opposite of an unsourced claim. The subject list
# is deliberately restricted to sources that cannot be this run's own output
# (papers, studies, analysts, filings): "the backtest reports" / "the data
# shows" is exactly how a model dresses up its own numbers (#1336), so
# data/backtest/strategy/report subjects do NOT count.
_ATTRIBUTION_RE = re.compile(
    r"(?:"
    r"\b(?:the\s+(?:papers?|studies?|researchers?|analysts?|surveys?"
    r"|regulators?|authorities|literature|authors?)"
    r"|analysts?|researchers?|literature|sec\s+filings?\b|filings?"
    r"|annual\s+filings?|quarterly\s+filings?|rating\s+agencies?)"
    r"\s+(?:reports?|estimates?|shows?|indicates?|suggests?|states?|claims?"
    r"|notes?|cites?|mentions?|reveals?|discloses?|publishes?|found"
    r"|calculated|computed|derived)\b"
    r"|"
    r"(?:论文|文献|分析师|研究机构|学者)"
    r"[^。，\n]{0,6}?(?:报告|显示|表明|指出|称|估计|发现)"
    r")",
    re.IGNORECASE,
)
# Measurement-shaped numbers for analysis claims: keeps the % sign and sign
# (unlike _numbers_without_dates_or_percent, which drops percentages on
# purpose). A bare integer is NOT a measurement — "252 个交易日年化" is the
# standard convention, not a claim about this run's analysis (#1032-style
# definitional prose must stay untouched). Dates can still look like
# measurements, so date masks run first.
_MEASURE_NUMBER_RE = re.compile(
    r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)\s*[%％]?"  # decimal: 1.21, -8.1%
    r"|[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)\s*[%％]"  # integer percent: 55%, 70%
)
# A forward-looking frame means the figure is a forecast, not a claim that a
# backtest/analysis measured it — the measurement gate only polices "measured
# facts" (#1336), forecasts stay under the "analysis, not advice" prompt rule.
_FORECAST_FRAME_RE = re.compile(
    r"(?:\b(?:forecast|expected|projected|predicted)\b|预计|预期|预测|估计|展望)",
    re.IGNORECASE,
)

# Metric family for a claim/evidence leaf, so a figure is only grounded by
# evidence of its own kind: an observed price must never stand in for an
# invented volatility (#1336).
_ANALYSIS_KIND_ALIASES = {
    "annualized_vol": "vol",
    "annualized_volatility": "vol",
    "volatility": "vol",
    "return_vol": "vol",
    "return_volatility": "vol",
    "vol": "vol",
    "max_drawdown": "drawdown",
    "maxdd": "drawdown",
    "drawdown": "drawdown",
    "sharpe": "sharpe",
    "sharpe_ratio": "sharpe",
    "win_rate": "win_rate",
    "hit_rate": "win_rate",
    "hitrate": "win_rate",
    "probability": "probability",
    "prob": "probability",
    "total_return": "return",
    "annual_return": "return",
    "cumulative_return": "return",
    "benchmark_return": "return",
    "excess_return": "return",
    "annualized_return": "return",
    "return": "return",
    "returns": "return",
    "ic_positive_ratio": "win_rate",
}

# Order matters: 最大回撤 is drawdown before 收益/return, and 年化波动率 is vol
# before the generic return branch.
_ANALYSIS_KIND_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:回撤|drawdown|maxdd|最大亏损)", re.IGNORECASE), "drawdown"),
    (
        re.compile(
            r"(?:波动率|波动性|volatility|annualized\s*vol|return\s*vol|年化波动)",
            re.IGNORECASE,
        ),
        "vol",
    ),
    (re.compile(r"(?:夏普|sharpe)", re.IGNORECASE), "sharpe"),
    (re.compile(r"(?:胜率|命中率|win\s*rate|hit\s*rate)", re.IGNORECASE), "win_rate"),
    (re.compile(r"(?:概率|probability|prob)", re.IGNORECASE), "probability"),
    # 年化/annualized alone ("| 年化 | 18.2% |") resolves to return so a
    # generic-header table cannot dodge the gate with the fragment the prose
    # detector (_ANALYSIS_METRIC_RE) already treats as a metric word.
    (re.compile(r"(?:收益|回报|收益率|回报率|年化|\breturns?\b|\bannualized\b)", re.IGNORECASE), "return"),
)

# A price's decline from a named observed high is two-point arithmetic, not
# the path-dependent maximum drawdown of a strategy or portfolio. Keep the
# exemption deliberately narrower than the general word "drawdown".
_PRICE_DECLINE_RE = re.compile(
    r"(?:自|从|较)[^;；。\n]{0,100}(?:高点|最高|峰值)[^;；。\n]{0,40}回撤"
    r"|\bdrawdown\s+from\s+(?:(?:the|its|observed|closing|annual|yearly|price)\s+){0,4}(?:high|peak)\b"
    r"|\b(?:high|peak)\b[^;\n]{0,70}\bdrawdown\b", re.IGNORECASE,
)
_PATH_DRAWDOWN_RE = re.compile(
    r"最大回撤|最大亏损|策略|组合|回测|净值|\b(?:max(?:imum)?[ ._-]*drawdown|maxdd|"
    r"strategy|portfolio|backtest|equity)\b", re.IGNORECASE,
)
_DECLINE_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_DECLINE_RATIO_RE = re.compile(
    rf"(?<![\d.])(?P<current>{_DECLINE_NUMBER})\s*[/÷]\s*"
    rf"(?P<high>{_DECLINE_NUMBER})\s*[-−]\s*1(?![\d.])"
)
_DECLINE_PERCENT_RE = re.compile(rf"(?P<sign>[-+−]?)(?P<number>{_DECLINE_NUMBER})\s*[%％]")
_RETURN_EQUALITY_RE = re.compile(
    rf"(?<![A-Za-z0-9_.,])(?P<opening>\()?\s*(?P<end>{_DECLINE_NUMBER})\s*[/÷]\s*"
    rf"(?P<start>{_DECLINE_NUMBER})\s*[-−]\s*1(?(opening)\s*\))"
    rf"(?(opening)(?:\s*[×*]\s*100%?)?)`?\s*=\s*(?:\*\*|__|`)?"
    rf"(?P<percent>[+−-]?{_DECLINE_NUMBER})\s*%"
)
_NEGATED_METRIC_TYPE_RE = re.compile(
    r"(?:非|并非|不是|不属于)\s*(?:最大)?回撤(?:统计量|统计指标)"
    r"|\bnot\s+(?:an?\s+)?(?:maximum\s+)?drawdown\s+(?:statistic|metric)\b",
    re.IGNORECASE,
)
# An annualized accounting figure or valuation multiple has its own units.
# Mark the complete noun phrase, so its modifier cannot become a generic
# "annualized return" header or borrow the type of a preceding performance metric.
_ACCOUNTING_MEASURE = (
    r"(?:营收|(?:营业|主营业务|销售)?收入|营业额|销售额|(?:营业|毛|净)?利润|"
    r"(?:经营|自由)?现金流|每股收益(?!率)|市销率|市盈率|市净率|估值(?:倍数)?|"
    r"(?<![A-Za-z])(?:(?:net|gross|operating|free)\s+)?(?:revenues?|sales|earnings|profits?|cash\s+flow|"
    r"EPS|EBIT(?:DA)?|P/?[ESB])(?![A-Za-z]))"
)
_ACCOUNTING_METRIC_RE = re.compile(
    r"(?:年化|\bannualized\b)\s*" + _ACCOUNTING_MEASURE
    + r"|" + _ACCOUNTING_MEASURE + r"\s*[(（]?\s*(?:年化(?!收益|回报|波动)|\bannualized\b(?!\s+(?:return|vol)))"
    r"|每股收益(?!率)",
    re.IGNORECASE,
)

# A quoted Treasury yield is a market observation, not a strategy's return.
# Keep the recognized instrument/tenor explicit: arbitrary "yield" prose must
# not borrow a price or a different maturity's observed percentage.
_BOND_YIELD_RE = re.compile(
    r"(?:(?:美债|(?:美国|中国)?国债|债券|(?:U\.?S\.?\s+)?Treasur(?:y|ies)|"
    r"government\s+bonds?|bonds?)[^;；。，\n|]{0,24}?(?:收益率|利率|\byields?\b|\brates?\b)"
    r"|\^(?:TNX|FVX|TYX|IRX)\s*(?:收益率|利率|yields?|rates?)"
    r"|(?:收益率|利率|yields?|rates?)\s*\^(?:TNX|FVX|TYX|IRX)"
    r"|\d+\s*[Yy](?![A-Za-z])\s*(?:名义|实际|实质|nominal|real)?\s*(?:收益率|利率|yields?)"
    r"|(?:长端|短端|长期|短期)\s*(?:名义|实际)?(?:收益率|利率))",
    re.IGNORECASE,
)
_TREASURY_YIELD_SYMBOLS = frozenset(_TREASURY_TENORS)
_BOND_NOUN = r"(?:美债|(?:美国)?国债|债券|(?:U\.?S\.?\s+|United\s+States\s+)?Treasur(?:y|ies)|government\s+bonds?|bonds?)"
_TENOR_TOKEN = r"(?<!\d)(\d+)\s*[-–]?\s*(年(?:期)?|周(?:期)?|个?月(?:期)?|years?|yrs?|y(?![A-Za-z])|weeks?|wks?|months?)"
_BOND_TENOR_BEFORE_RE = re.compile(_TENOR_TOKEN + r"\s*" + _BOND_NOUN, re.IGNORECASE)
_BOND_TENOR_AFTER_RE = re.compile(
    _BOND_NOUN + r"\s*(?:收益率|利率|yields?|期限为|期限|maturity)?\s*[(（]?\s*" + _TENOR_TOKEN,
    re.IGNORECASE,
)
_BOND_TENOR_YIELD_RE = re.compile(
    _TENOR_TOKEN + r"\s*(?:名义|实际|实质|nominal|real)?\s*(?:收益率|利率|yields?)", re.IGNORECASE,
)
_INVESTMENT_RETURN_FRAME_RE = re.compile(
    r"策略|组合|投资|年化|回测|基金|\b(?:strategy|portfolio|investment|annualized|backtest|fund)\b",
    re.IGNORECASE,
)
_YIELD_CONDITION_RE = re.compile(
    r"条件|前提|阈值|情景|若|如果|一旦|\b(?:if|when|scenario|threshold|trigger)\b", re.IGNORECASE,
)
_YIELD_OBSERVATION_RE = re.compile(
    r"当前|目前|最新|现为|现报|实测|观测到|观察到|已(?:经|经到|经降至)?|曾|历史|最高|最低|高点|低点|"
    r"\b(?:currently|latest|observed|recorded|historical|was|has|had|high|low)\b", re.IGNORECASE,
)


def _bond_yield_spans(text: str, inherited_symbol: str | None = None) -> list[tuple[int, int]]:
    """A bare yield may inherit one explicit Treasury index, never a return."""
    spans = [(match.start(), match.end()) for match in _BOND_YIELD_RE.finditer(text)]
    local_symbols = _scan_symbols(text)
    if (len(local_symbols & _TREASURY_YIELD_SYMBOLS) == 1
            or inherited_symbol and not local_symbols):
        for match in re.finditer(r"收益率|利率|\byields?\b", text, re.IGNORECASE):
            if any(start <= match.start() < end for start, end in spans):
                continue
            prefix = re.split(r"[,，;；。|]", text[:match.start()])[-1]
            if not _INVESTMENT_RETURN_FRAME_RE.search(prefix):
                spans.append((match.start(), match.end()))
    return spans
_NON_US_BOND_RE = re.compile(
    r"(?:日本|中国|德国|英国|法国|意大利|西班牙|澳大利亚|加拿大|韩国|印度|巴西|欧元区|瑞士|新加坡)"
    r"\s*(?:\d+\s*(?:年(?:期)?|Y))?\s*(?:国债|美债|政府债券|债券|(?:名义|实际)?收益率)|"
    r"\b(?:Japan(?:ese)?|China|Chinese|German(?:y)?|UK|United\s+Kingdom|British|French|France|"
    r"Italian|Italy|Spanish|Spain|Australian|Canadian|Korean|Indian|Brazilian|Swiss|Singapore)"
    r"\s+(?:\d+[- ]years?\s+)?(?:government\s+)?(?:bonds?|Treasur(?:y|ies))\b",
    re.IGNORECASE,
)


def _bond_tenors(text: str) -> set[tuple[int, str]]:
    """Read a bond's stated maturity, not a preceding historical window."""
    result = set()
    for pattern in (_BOND_TENOR_BEFORE_RE, _BOND_TENOR_AFTER_RE, _BOND_TENOR_YIELD_RE):
        for match in pattern.finditer(text):
            number, unit = match.groups()
            unit = unit.casefold()
            kind = "year" if unit.startswith(("年", "y")) else "week" if unit.startswith(("周", "w")) else "month"
            result.add((int(number), kind))
    return result


_OTHER_METRIC_MARKER_RE = re.compile(
    r"\b(?:RSI|MACD|SMA|EMA|ATR|ADX|CCI|OBV|KDJ|BOLL|VWAP)(?:\d+)?\b|"
    r"(?:布林(?:上|中|下)轨|(?:\d+\s*日)?均线)", re.IGNORECASE,
)
_METRIC_NARRATIVE_RE = re.compile(
    r"收复|站稳|跌破|上破|回落|抬升|出现|若|如果|一旦|"
    r"\b(?:if|when|rises?|falls?|recovers?|breaks?|crosses?)\b", re.IGNORECASE,
)

# Definitional prose ("夏普比率大于 1.0 通常被认为较好") states a convention,
# not a measurement this session produced (#1336: preserve explicitly labelled
# definitions). The bare 通常 alone is deliberately not enough — "通常实现
# 18.2% 年化" is a measured claim.
_DEFINITION_FRAME_RE = re.compile(
    r"(?:通常(?:认为|被?认为|说来|指|用于)|一般认为|定义为|是指|惯例|"
    r"conventionally|typically\s+(?:considered|regarded|seen)|"
    r"generally\s+(?:accepted|considered|regarded)|by\s+convention)",
    re.IGNORECASE,
)

# A categorical "all N-month windows were profitable" claim carries only an
# integer window length, which _MEASURE_NUMBER_RE deliberately ignores; it is a
# measured fact about the run and needs a window-producing analysis result.
_CATEGORICAL_WINDOW_RE = re.compile(
    r"(?:所有|全部|每个|任何|each|every|all)[\s\S]{0,40}?"
    r"(?:窗口|区间|windows?|periods?)[\s\S]{0,30}?"
    r"(?:正收益|均为正|都为正|盈利|上涨|positive|profitable)",
    re.IGNORECASE,
)
_DERIVATION_RE = re.compile(
    r"(?:\bderived\b|\bcalculated\b|\bformula\b|\bbased on\b|计算|推导|公式|基于)",
    re.IGNORECASE,
)
# "从 2026-08-03 的 100.0 涨到 2026-09-02 的 112.4" / "rose from 100.0 to
# 112.4": a return figure framed as growth between two endpoints is
# arithmetic on sourced inputs, not an invented backtest metric (#1338
# review). The frame alone never grounds anything — the values must also
# match an observed endpoint pair exactly (see _return_derived_from_observed).
_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_])[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
    r"(?![A-Za-z0-9_])"
)
# Full-width ASCII characters are spelling variants, not different numeric
# types. A one-character translation preserves offsets used by price scopes;
# broad NFKC normalization would expand some symbols and lose that alignment.
_NUMERIC_TYPOGRAPHY_TRANSLATION = {
    codepoint: codepoint - 0xFEE0 for codepoint in range(0xFF01, 0xFF5F)
    if codepoint not in {0xFF0C, 0xFF0F}
} | {0x3000: ord(" ")}


def _normalize_numeric_typography(text: str) -> str:
    normalized = text.translate(_NUMERIC_TYPOGRAPHY_TRANSLATION)
    # Convert numeric enumeration/fraction separators only. Turning the prose
    # provenance separator in "yahoo／USD" into a slash invents a FX ticker.
    normalized = re.sub(r"(?<=\d)(\s*)／(\s*)(?=\d)", r"\1/\2", normalized)
    # A prose comma is a clause boundary, not numeric punctuation. Translate
    # only actual full-width thousands separators, preserving every offset.
    return re.sub(r"(?<=\d)，(?=\d{3}(?!\d))", ",", normalized)


_PRICE_CURRENCY_SUFFIX = (
    r"(?:美元|港元|欧元|日元|人民币|元|美金|"
    r"(?:" + "|".join(sorted(FIAT_CODES | _CRYPTO_QUOTE_ASSETS))
    + r")(?![A-Za-z])|[$€£¥￥])"
)


# A line-leading ordered-list marker ("1. **标题**") is prose structure, not a
# number. Without masking it, "1." is parsed as a float and rejected downstream
# as a numeric_claim_conflict against an observed OHLC range (#BUGS-1). The
# pattern only matches a digit run at the start of a line followed by "." or ")"
# and whitespace, so an in-text decimal like "1.5" (digit after the dot) is
# never affected.
_MD_LIST_ITEM_RE = re.compile(r"^\s*\d+[.)]\s+", re.MULTILINE)

# A sensitivity denominator describes the scale of a hypothetical change.
# "For each one-point decline" does not assert that a decline occurred.
# Mask just the unit step; its measured effect, probability or outcome still
# has to pass every ordinary grounding check.
_SENSITIVITY_UNIT_RE = re.compile(
    r"每\s*(?:变动|变化|波动|上升|下降|上调|下调|增加|减少|提高|降低|回落|回升|上行|下行)"
    r"\s*(?:一|1)\s*个?\s*(?:百分点|基点)"
    r"|\b(?:each|every|per)\s+(?:one|1)[ -]+(?:percentage|basis)[ -]+point"
    r"[ -]+(?:change|increase|decrease|rise|fall|move|decline)\b",
    re.IGNORECASE,
)
# In 任一成立 ("if any of these holds"), 一 belongs to the determiner and
# 成 belongs to the verb. Dropping every 成 followed by 立 would also allow
# an actual fraction in “仓位减一成立即平仓”.
_CONDITION_DETERMINER_RE = re.compile(r"(?:任一|其一|之一|逐一|一一)(?=成立)")
_QUANTITATIVE_PHRASE_RE = re.compile(
    r"[\d]+(?:[.,]\d+)*\s*(?:%|％)?|[%％$€£¥]|[百千]分之[零〇一二两三四五六七八九十百千万亿点]*|"
    r"[零〇一二两三四五六七八九十百千万亿]+(?:点[零一二三四五六七八九]+)?"
    r"(?:个百分点|个基点|成|美元|元钱|美分|万点|千点)|"
    r"(?:[单双一二两三四五六七八九几]位数)(?:的)?(?:百分比|涨幅|收益率|回报率)|"
    r"\b(?:single|double|triple)[ -]digit\s+(?:percent(?:age)?s?|returns?|gains?|losses?)\b|"
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|hundred|thousand|million)"
    r"\s+(?:percent(?:age)?|points?|dollars?|euros?|yuan)\b", re.I,
)
# Unitless identity constants in a symbolic rate formula are not quoted prices.
# Without this mask, ``1 - 单边成本率`` in a position-sizing formula is read as
# a one-yuan price merely because the same clause also mentions a close price.
# Keep the relaxation narrow: only 0/1 directly participating in arithmetic
# with a token explicitly labelled as a rate is removed.
_RATE_FORMULA_IDENTITY_RE = re.compile(
    r"\b[01](?=\s*[-+]\s*(?:[A-Za-z_][A-Za-z0-9_]*_?rate\b|[^\d\s()+*/=-]{0,12}(?:成本率|费率|税率|滑点率)))",
    re.IGNORECASE,
)
# A symbolic close-to-close return definition contains only named fields and
# fixed unitless constants. A numeric input/result is not part of that syntax.
_SYMBOLIC_CLOSE_RETURN_RE = re.compile(
    r"\(\s*(?:(?:当日|本日|今日|当期|本期)?收盘价?\s*[/÷]\s*"
    r"(?:(?:前一(?:个)?交易日|上一(?:个)?交易日|前日|昨日|前期|上期)收盘价?|前收|昨收)"
    r"|(?:(?:current|today's|ending)\s+)?close\s*[/÷]\s*(?:previous|prior|starting)\s+close)"
    r"\s*[-−]\s*1\s*\)(?:\s*[*×]\s*100(?!\d|\.\d|\s*" + _PRICE_CURRENCY_SUFFIX + r")%?)?",
    re.IGNORECASE,
)
# re.ASCII keeps ``\b`` a *byte* word boundary. Without it, ``\w`` is
# Unicode-aware and CJK letters count as word characters, so a date that runs
# straight into Chinese text -- "(2026-07-14最低)" -- has no boundary after
# "14" and is left unmasked, contributing 2026/7/14 as candidate prices that
# reject a correct report (#1122).
_DATE_RE = re.compile(r"\b(?:19|20)\d{2}[-/]\d{1,2}[-/]\d{1,2}\b", re.ASCII)
# A year-less "8/5" is how a trading day is written in running prose, and it
# contributed 8 and 5 as candidate prices (#983). The month and day ranges are
# bounded, and both sides are fenced off from a longer slash run, so the window
# enumeration "20/50/200-day" cannot be mistaken for a date. Reports also write
# the same day as "08-10(一)" or "08-10盘中"; that dash form is masked by
# ``_DASH_DATE_RE`` below, where a zero-padded month or a weekday/session
# marker is required so a quoted price range like "8-10 元" stays checkable.
_SHORT_DATE_RE = re.compile(
    r"(?<![\d/$€£¥￥])(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12]\d|3[01])"
    r"(?![\d/]|\s*" + _PRICE_CURRENCY_SUFFIX + r")", re.IGNORECASE,
)
# A report writes a trading day as "08-10(一)" or "08-10盘中", and the dash form
# leaked 8 and 10 as candidate prices exactly as "8/5" once did. The dash is
# NOT symmetric with the slash, though: it also separates a range, and "目标价
# 10-20 元" must stay checkable. So the two halves are split -- a zero-padded
# month (01-09) is a formatting intent no price range imitates, while 10/11/12
# have to carry a weekday or session marker to read as a date.
_ZONED_CLOCK = (
    r"(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?\s*"
    r"(?:UTC|GMT|EST|EDT|ET|CST|CDT|PST|PDT)(?![A-Za-z])"
)
_ZONED_CLOCK_RE = re.compile(r"(?<![\d.:])" + _ZONED_CLOCK, re.IGNORECASE)
_DASH_DATE_RE = re.compile(
    r"(?<![\d./$€£¥￥-])(?:"
    r"0[1-9]-(?:0[1-9]|[12]\d|3[01])"
    r"|1[0-2]-(?:0[1-9]|[12]\d|3[01])"
    r"(?=\s*(?:[(（]\s*(?:周|星期)?[一二三四五六日天]\s*[)）]"
    r"|盘中|盘后|盘前|(?:的\s*)?(?:收盘|开盘|最低|最高|低点|高点)|前低|前高|见底|见顶"
    r"|(?:收|开|报)\s*(?:于|在)?\s*[*`]*\d|公告|披露|发布|交易日|当日|单日|当天"
    r"|的\s*[*`]*\d"
    rf"|{_ZONED_CLOCK}"
    r"|\s*(?:close|open|intraday|low|high)\b))"
    r")(?![\d/-]|\.\d|\s*" + _PRICE_CURRENCY_SUFFIX + r")",
    re.IGNORECASE,
)
# A parenthetical date attached to an amount ("5.75 (11-12)") is distinct
# from a pair of prices with its own currency unit ("股价 (11-12 元)").
_TRAILING_DATE_RE = re.compile(
    r"(?<=\d)\s*(?:元|美元|港元|[A-Z]{3})?\s*[(（]\s*"
    r"(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])\s*[)）]"
)
# A date introduced by an explicit as-of label may end at a parenthesis,
# e.g. "当周（截至 11-06）最低 358.94". Do not mask a bare dash range or a
# currency-bearing span: "价格 11-30 美元" must still be checked as prices.
_CONTEXTUAL_DASH_DATE_RE = re.compile(
    r"(?:截至|截止|\bas\s+of\b|\bdated\b)\s*"
    r"(?:0?[1-9]|1[0-2])-(?:0?[1-9]|[12]\d|3[01])"
    r"(?![\d/.-]|\s*(?:美元|港元|欧元|日元|人民币|元|美金|"
    r"(?:" + "|".join(sorted(FIAT_CODES | _CRYPTO_QUOTE_ASSETS))
    + r")(?![A-Za-z])|[$€£¥]))",
    re.IGNORECASE,
)
# A report also joins two trading days with a slash: "（08-17/08-27 前高转支撑）".
# ``_DASH_DATE_RE`` fences itself off from a trailing slash, so the first date
# went unmasked and contributed 8 and 17 as candidate prices, which the OHLC
# comparator then rejected as conflicting with a range the report had quoted
# correctly. A slash-joined run of month-day dates is one date reference, so the
# whole span masks as a unit.
_DASH_DATE_PAIR_RE = re.compile(
    r"(?<![\d/-])(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])"
    r"(?:\s*/\s*(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01]))+"
    r"(?![\d/-])"
)
# A level stated as a RANGE has the same shape: the separator touches the
# second number, so masking "目标价 10" left "-20" behind and a negative price
# matches no OHLC window at all -- a guaranteed rejection of a correct draft.
# The tail is optional, so a single-value level is unaffected.
_RANGE_TAIL = r"(?:\s*[-–—~～至到]\s*[-+]?\d[\d,]*(?:\.\d+)?)?"

# A percentage range masks only its upper bound through the "%" tail check
# below, because the sign touches the second number: "1–2%" left 1 behind
# (#983). Mask the span as a whole.
_PERCENT_RANGE_RE = re.compile(
    r"\d[\d,]*(?:\.\d+)?\s*[-–—~至]\s*\d[\d,]*(?:\.\d+)?\s*[%％]"
)
# A percentage-POINT delta is not a quoted price. "~3.6pp below Penumbra"
# describes a margin gap; left unmasked the ".6" is consumed as a decimal
# and the number reaches the OHLC comparator, which then rejects an
# otherwise correct fundamentals answer and demands `get_market_data` to
# substantiate a claim that has nothing to do with price.
# The trailing "%" spellings are already handled above; this covers the
# percentage-point spellings, which the percent masks never matched.
# The Chinese units take an optional measure word ("3.6 个百分点" is the
# ordinary spelling; bare "3.6 百分点" is the rare one) and are matched
# without a trailing \b: after a CJK character \b requires a non-word
# character to follow, so "下降 3.6 个百分点后企稳" would not match. The
# ASCII units keep \b, which is what stops "3.6ppm" being read as pp.
_PERCENTAGE_POINT_RE = re.compile(
    r"[-+~≈]?\s*\d[\d,]*(?:\.\d+)?\s*"
    r"(?:(?:pp|ppt|ppts|bps|bp)\b|个?(?:百分点|基点))",
    re.IGNORECASE,
)
# Localized calendar text carries digits that the ISO pattern above leaves
# behind: "8 月 3 日" otherwise contributes 8 and 3 as candidate prices.
_LOCALIZED_DATE_RE = re.compile(
    r"(?:(?:19|20)\d{2}\s*年\s*)?\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?|(?:19|20)\d{2}\s*年"
)
# Durations describe a window or maturity, not a measured instrument value.
# Keep this separate from general quantities: an unhandled ticker's holdings,
# percentages and indicator readings still need evidence. In particular 日元
# is a currency, so a "20/50 日元" price must never become a day count.
_DURATION_WITH_UNIT_RE = re.compile(
    r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)?"
    r"(?:\s*/\s*\d+(?:\.\d+)?)*"
    r"(?:\s*[-–—~至]\s*\d+(?:\.\d+)?)?\s*[-–—]?\s*"
    r"(?:个?交易日|个月(?:期)?|月期|周(?:期)?|天(?:期)?|日(?!元)|年(?:期)?|"
    r"(?:wks?|weeks?|months?|days?|years?|yrs?)(?![A-Za-z]))",
    re.IGNORECASE,
)
# A technical-window enumeration can omit its day unit: "20/50/200 均线".
# Only a window name or parameter syntax makes these integers periods;
# "20/50 美元" and the value after "SMA(20)=99999" remain price candidates.
_TECHNICAL_PERIOD_LIST = (
    r"\d{1,4}(?:(?:\s*[/,，、]\s*(?:and\s+|及|和|与)?|"
    r"\s*(?:及|和|与)\s*|\s+and\s+)\d{1,4}){0,11}"
)
_TECHNICAL_WINDOW_COUNT = (
    r"(?:(?:[一二三四五六七八九十两]|1[0-2]|[1-9])\s*(?:条|根)|"
    r"(?:the\s+)?(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve))"
)
_TECHNICAL_WINDOW_UNIT = r"(?:个?交易日|日|天|期|[-–—]?\s*(?:days?|periods?)(?![A-Za-z]))"
_TECHNICAL_WINDOW_RE = re.compile(
    r"(?<![A-Za-z0-9_.])" + _TECHNICAL_PERIOD_LIST + r"\s*"
    r"(?:" + _TECHNICAL_WINDOW_UNIT + r"\s*)?"
    r"(?:" + _TECHNICAL_WINDOW_COUNT + r"\s*)?"
    r"(?:日(?:线)?均线|移动平均线|均线|期均线|"
    r"(?:moving\s+averages?|(?:SMA|EMA|MA)\s+windows?)(?![A-Za-z]))"
    r"(?!\s*" + _PRICE_CURRENCY_SUFFIX + r")"
    r"|(?<![A-Za-z0-9_])(?:SMA|EMA|MA)\s*\(\s*\d+(?:\s*/\s*\d+)*\s*\)"
    r"|(?<![A-Za-z0-9_])(?:SMA|EMA|MA)\d+(?:\s*/\s*\d+)+"
    r"(?![\d./]|\s*" + _PRICE_CURRENCY_SUFFIX + r")",
    re.IGNORECASE,
)
# An aggregate amount is not a quoted price. "100 股成本 820 CNY" states a
# position cost; comparing 820 against a per-share OHLC range is a category
# error. The tradeoff is that a per-share figure written only as "成本 8.20"
# goes unchecked — provenance still requires symbol, source, and currency.
_AGGREGATE_AMOUNT_RE = re.compile(
    r"(?:成本|总额|总价|总市值|市值|合计|金额|cost|total|notional|market value)"
    r"\s*(?:为|是|约)?\s*[:：]?\s*[-+]?\d[\d,]*(?:\.\d+)?"
    r"|\d[\d,]*(?:\.\d+)?\s*(?:万亿|亿|万|千)\s*"
    r"(?:现金(?:回笼|流|收入|支出)?|回款|对价|资金|现金流|营收|收入|利润|市值|成交额|金额)",
    re.IGNORECASE,
)
# EPS and stock quotations share a per-share unit. Bind only the number
# immediately after an earnings label, leaving nearby quotes available.
_EARNINGS_PER_SHARE_RE = re.compile(
    r"(?:每股(?:收益(?!率)|盈利|利润)|(?<![A-Za-z0-9_])(?:EPS|earnings\s+per\s+share)(?![A-Za-z0-9_]))"
    r"\s*[*`]*\s*(?:为|是|约|[:：=]|of\b|was\b|is\b)?\s*[*`]*\s*"
    r"(?:[$¥￥€£]|人民币|USD|CNY|HKD)?\s*[-+]?\d[\d,]*(?:\.\d+)?",
    re.IGNORECASE,
)
# A security identifier can introduce a new subject inside a quote clause.
# Only recognize labelled codes, never six digits following a price word.
_LABELLED_SECURITY_CODE_RE = re.compile(
    r"(?:(?:转债|债券|可交换债|国债|股票|基金|ETF)(?:代码)?[”’」』]*\s*[(（]\s*"
    r"(?=[*`]*\d{5,6}[*`]*\s*[)）])"
    r"|(?:证券|股票|债券|转债|基金|交易|合约)?代码\s*(?:为|是|[:：])?\s*"
    r"|\b(?:ticker|security code|stock code|bond code)\s*[:：]?\s*)"
    r"[*`]*(?P<code>\d{5,6})(?![\d.]|\s*" + _PRICE_CURRENCY_SUFFIX + r")",
    re.I,
)
# Quantities, horizons, lot sizes, and lookback windows are unit-bearing:
# "100 股", "1–4 周", "3 个月", "52-week", "20/50/200-day". None are prices.
# The hyphenated English compound needs its own branch: the range alternation
# consumes "-4" in "1-4 周" but stalls on "-week", which left 52 behind to be
# compared against an OHLC range (#1001). The slash enumeration shares a single
# trailing unit, so "20/50/200-day" has to be masked as one span or its first
# two window lengths survive. ASCII units carry a trailing word boundary so
# "120 more" is not read as a quantity; the CJK branch cannot, because 周 and
# 内 are both word characters and "1–4 周内" must still mask.
_QUANTITY_WITH_UNIT_RE = re.compile(
    r"\d[\d,]*(?:\.\d+)?"
    r"(?:\s*/\s*\d[\d,]*(?:\.\d+)?)*"
    r"(?:\s*[-–—~至]\s*\d[\d,]*(?:\.\d+)?)?"
    r"\s*[-–—]?\s*"
    r"(?:"
    r"(?:股|手|张|份|口|笔|倍|个月|周|天|日(?!元)|年|次|个交易日|项|行)"
    r"|(?:shares?|contracts?|lots?|units?|sessions?|bars?|periods?|"
    r"wks?|weeks?|months?|days?|years?|yrs?)\b"
    r")",
    re.IGNORECASE,
)
# A query result count is not an instrument quote, including a missing
# instrument's "search_symbol(...) 返回 0 条". Mask only the labelled count;
# a current price elsewhere in the same missing-data statement still needs
# evidence and must not inherit an exemption from the failed lookup.
_QUERY_RESULT_COUNT_RE = re.compile(
    r"(?:返回|查到|查得|命中|检索到|搜索到|找到)(?:了)?\s*\d[\d,]*\s*"
    r"(?:条(?:结果|记录|匹配)?|个(?:结果|记录|匹配|候选(?:项|标的)?))"
    r"|\b(?:return(?:ed|s)?|found|matched)\s+\d[\d,]*\s+"
    r"(?:results?|records?|matches?|candidates?)\b",
    re.IGNORECASE,
)
# The number of inputs is not the price of one input. Keep the count in
# the unsourced-instrument check; claiming to have samples still needs data.
_PRICE_SAMPLE_COUNT_RE = re.compile(
    r"(?<![\d.])\d+\s*(?:个|条|笔)\s*(?:日|周|月)?(?:开盘|收盘)价"
    r"|(?<![\d.])\d+\s+(?:(?:daily|weekly|monthly)\s+)?(?:closing|opening)\s+prices\b",
    re.IGNORECASE,
)
# A conviction reading is on a labelled scale, not a price scale: the 6 in
# "CONFIDENCE: 6" is bounded by the label that introduces it. Only the value
# bound to the label is masked, so a genuine quote elsewhere in the same
# clause is still checked. The optional denominator covers "6/10" (#1001).
_LABELLED_SCORE_RE = re.compile(
    r"(?:confidence|conviction|score|rating|probability|odds|weighting|"
    r"置信度|信心|评分|得分|概率|胜率)"
    r"\s*(?:is|of|=|为|是)?\s*[:：]?\s*"
    r"[-+]?\d[\d,]*(?:\.\d+)?(?:\s*/\s*\d[\d,]*(?:\.\d+)?)?",
    re.IGNORECASE,
)
# A named indicator reads on its own scale — "RSI of 46.7" is bounded at 100,
# not quoted in the instrument's currency. The name must be adjacent to the
# value, so a bare number elsewhere in the clause stays checked. Only
# unambiguous indicator names are listed: generic words such as "momentum" or
# "volatility" sit too close to price prose to mask safely.
_INDICATOR_VALUE_RE = re.compile(
    r"\b(?:rsi|macd|atr|adx|cci|obv|kdj|boll|dif|dea|vix|iv|"
    r"sharpe|sortino|beta)\b"
    r"(?:\s*\([^)]{0,20}\))?"
    # #1354: "RSI below 30" / "sharpe above 1" — a directional connective is
    # part of the indicator reading, so the reading's number stays masked.
    # Only indicator NAMES get these connectives; a price word with
    # "below/above" ("close above 2500") is an observed-value claim and
    # matches none of these names, so it stays gated.
    r"\s*(?:is|at|of|reads?|=|为|是|below|above|under|over)?\s*[:：]?\s*"
    r"[-+]?\d[\d,]*(?:\.\d+)?",
    re.IGNORECASE,
)
# A currency token may sit between a level marker or comparison operator and
# the number: "收盘 <$2.86", "目标位 C$6.80", "trigger at $119.68". Without
# it, the number survives masking and is compared against observed OHLC as a
# price claim even though it is a prospective level, not an observed quote.
_CURRENCY_TOKEN = r"(?:\$|US\$|C\$|HK\$|CAD|USD|CNY|HKD|¥|￥)?"

# An order line is an instruction, not an observation. "100 @ $3.50" states
# where a limit sits and "100" is a share count that was never a price at all,
# yet both went to the OHLC check and rejected a weekly update whose quotes
# were correct. This is the same category as the target/stop levels below -- a
# level the report proposes, not one the data source reported.

# #1354: a signal value trailing an arrow or a signal word ("sinal +1",
# "-> +1", "触发 +1", "Sinal: +1") is the formula's output, not an observed
# price. Signal values are small integers (a +/-1 signal, a 1-10 score); a
# multi-digit price never follows these words, so the digit bound keeps
# "close -> 2500" (a price claim written in arrow notation) gated. The colon
# is optional ("Sinal: +1" — ASCII '.' is not a clause separator, so this can
# sit in the same clause as the price word), the sign may be spaced ("sinal
# - 1"), and the lookahead stops the bound from masking the first two digits
# of a longer number ("signal 2500" keeps the full 2500 gated).
_SIGNAL_VALUE_RE = re.compile(
    r"(?:\b(?:signal|sinal|trigger|triggers|triggered|dispara|信号|触发)\b[:：]?"
    r"|->|→|=>)"
    r"\s*[-+]?\s*\d{1,2}(?:\.\d+)?(?!\d)",
    re.IGNORECASE,
)
_ORDER_LEVEL_RE = re.compile(
    r"(?:"
    # (a) "<qty> [股|shares] @ <price>" -- the whole clause, quantity included
    r"\d[\d,]*(?:\.\d+)?\s*(?:股|shares?)?\s*@\s*"
    + _CURRENCY_TOKEN + r"\s*[-+]?\d[\d,]*(?:\.\d+)?"
    r"|"
    # (b) an order label, optionally carrying its own "<qty> @", then the level.
    # There is deliberately no bare "@ <price>" branch: dates are masked before
    # this runs, so "收盘 2026-08-10 @ 8.20" would arrive here as "@ 8.20" and a
    # genuinely observed close would stop being checked. 买入价 / 卖出价 are
    # absent for the same reason -- in running prose they name a price the
    # report says it observed, not an instruction it proposes.
    r"(?:挂单|限价单|限价|委托价?|订单"
    r"|limit\s+(?:order|price)|\bGTC\b|\bGTD\b|\bIOC\b|\bFOK\b)"
    r"\s*(?:为|是|at|=)?\s*[:：]?\s*"
    r"(?:\d[\d,]*(?:\.\d+)?\s*(?:股|shares?)?\s*@\s*)?"
    + _CURRENCY_TOKEN + r"\s*[-+]?\d[\d,]*(?:\.\d+)?"
    r")" + _RANGE_TAIL,
    re.IGNORECASE,
)
# A historical reference names a price the instrument once traded at — an
# all-time high, a 52-week extreme — and the answer is not claiming it as
# today's observed quote. "8/12 高 149.60 为 6/16 ATH 225.64 以来最高" was
# rejected because 225.64 (the June ATH) fell outside this session's observed
# OHLC range. The marker must be adjacent to the number, so a plain field
# reading such as "8/12 高 149.60" stays checked: its 高 carries no historical
# qualifier. "创历史新高" shares the 历史新高 marker and is masked with it; the
# relaxation follows the same trade-off as prospective levels — the historical
# extreme is a reference, not an assertion about the current bar.
_REFERENCE_LEVEL_RE = re.compile(
    r"(?:"
    r"\bATH\b|all[- ]?time\s+(?:high|low)|"
    r"52\s*[- ]?W(?:EEK)?\s*(?:high|low)|52\s*[- ]?W(?:EEK)?\s*高(?:点|位)?|"
    r"52\s*周(?:高|低)(?:点|位)?|"
    r"历史(?:最高|最低|新高|新低|高|低)(?:点|位|价)?|"
    r"上市以来(?:最高|最低)(?:点|位|价)?"
    r")"
    r"\s*(?:of|为|是|约|at)?\s*[:：]?\s*\(?"
    r"\s*" + _CURRENCY_TOKEN + r"\s*[-+]?\d[\d,]*(?:\.\d+)?" + _RANGE_TAIL,
    re.IGNORECASE,
)
# A date-anchored reference puts the historical extreme after the number:
# "7/10(150.57)以来最高" and "highest since 7/10 (150.57)". The parenthesized
# value is the earlier high/low, not a current quote, and was rejected against
# the session's observed window (which does not reach back to July).
_SINCE_REFERENCE_RE = re.compile(
    r"[-+]?\d[\d,]*(?:\.\d+)?\s*\)?\s*以来(?:最高|最低|高|低)(?:点|位)?"
    # Dates are masked before this runs, so "since 7/10 (150.57)" has lost its
    # date digits by the time the connector is matched.
    r"|(?:highest|lowest)\s+since[^0-9\n]{0,16}"
    r"[-+]?\d[\d,]*(?:\.\d+)?",
    re.IGNORECASE,
)
# A validation report cites a plan file by line number — "~line 206",
# "第 206 行" — and the number is a document location, not a price. Before
# this mask, "**文档 ~line 206「…」不成立" contributed 206.0 as a candidate
# price claim and was rejected against the observed OHLC range.
_LINE_REFERENCE_RE = re.compile(
    r"(?:~\s*)?\blines?\b\s*[:#]?\s*\d{1,5}(?:\s*[-–—至~]\s*\d{1,5})?"
    r"|第\s*\d{1,5}(?:\s*[-–—至~]\s*\d{1,5})?\s*行"
    r"|行\s*[:：]?\s*\d{1,5}(?:\s*[-–—至~]\s*\d{1,5})?",
    re.IGNORECASE,
)
# A numbered markdown heading ("### 6. 关键价位") names a section index, not
# a price. The ordered-list mask only covers line-leading "1." and stops at
# the "### " prefix, so the section number was extracted as a claim.
_NUMBERED_HEADING_RE = re.compile(r"(?m)^\s*#{1,6}\s*\d+(?:[.、．])?\s*")
# A ratio ("6:1 折算", "10:1") names a conversion basis, not a quote price.
_RATIO_RE = re.compile(r"\d+(?:\.\d+)?\s*[:：]\s*\d+(?:\.\d+)?")
# A currency conversion cited inside a report ("USD/CAD≈1.36") is a basis, not
# an instrument quote. But `EUR/USD` IS this project's canonical forex symbol
# (``backtest/engines/forex.py``, and akshare_loader accepts the slash form), so
# masking every ``AAA/BBB <number>`` would stop checking real FX quotes on a
# first-class market — an invented rate would pass. The pair form therefore
# requires an approximation marker, which a conversion basis carries and a quote
# does not: "USD/CAD≈1.36" is masked, bare "USD/CAD 1.36" stays checked. The
# labelled 汇率 / "exchange rate" form is unambiguous and needs no marker.
_FX_RATE_RE = re.compile(
    r"[A-Z]{3}\s*/\s*[A-Z]{3}\s*(?:≈|~|约)\s*\d+(?:\.\d+)?"
    r"|(?:汇率|FX\s*rate|exchange\s+rate)\s*(?:≈|~|=|为|是)?\s*\d+(?:\.\d+)?",
    re.IGNORECASE,
)
# A trading plan quotes levels it does not claim to have observed. In the
# committee report attached to #983, "收盘 ≥6.45 且量 ≥35M手" is an entry
# trigger, "年线 4.63 成目标区" is a target zone, and neither asserts anything
# about what the instrument traded at. Compared against observed OHLC evidence
# they were reported first as numeric_claim_unavailable (before the run fetched
# prices) and then as numeric_claim_conflict (after it did) — the same false
# positive under two codes.
#
# This is a real relaxation, so every branch is span-local and anchored to the
# token that makes the number prospective, never to a word elsewhere in the
# clause: "现价 5.97，目标位 6.45" masks 6.45 and still checks 5.97. An
# assertion carries no such token and stays checked.
#
# Branch (d) accepts a conditional opener. A number inside "若收盘 5.36" is a
# hypothesis, and a hypothesis does not misrepresent observed data the way a
# bare quote does — but it is the widest branch here, so it requires the opener
# to PRECEDE the number with no digits in between, which keeps it from reaching
# back over an assertion that was already made.
_PROSPECTIVE_LEVEL_RE = re.compile(
    r"(?:"
    # (a) comparison operator immediately before the number
    r"(?:>=|<=|≥|≤|>|<|大于|小于|不低于|不高于|高于|低于)"
    r"\s*" + _CURRENCY_TOKEN + r"\s*[-+]?\d[\d,]*(?:\.\d+)?" + _RANGE_TAIL
    + r"|"
    # (b) a level marker introducing the number
    r"(?:目标位|目标区|目标价|均值目标(?:价)?|平均目标(?:价)?|止损位?|止盈位?|触发价|触发位|触发点|上看|下看|"
    r"支撑(?:阶梯|位|线)?|阻力(?:位|线)?|压力位|压力线|support(?:\s+(?:level|line|zone))?|"
    r"resistance(?:\s+(?:level|line|zone))?|target\s+(?:price|level|zone)|trigger|stop[-\s]?loss|take[-\s]?profit)"
    r"\s*(?:为|是|至|到|on|at|of|=)?\s*[:：]?\s*"
    + _CURRENCY_TOKEN
    + r"\s*[-+]?\d[\d,]*(?:\.\d+)?" + _RANGE_TAIL
    + r"|"
    # (c) the number followed by a level marker
    r"" + _CURRENCY_TOKEN + r"[-+]?\d[\d,]*(?:\.\d+)?" + _RANGE_TAIL
    + r"\s*(?:一线|附近)?\s*(?:成为?|作为|是)?\s*"
    r"(?:目标区|目标位|止损位|止盈位)"
    r"|"
    # (d) a conditional opener before the number, digits fencing the reach
    r"(?:若|如果|一旦|倘若|假如|\bif\b|\bwhen\b|\bshould\b)[^0-9\n]{0,12}"
    r"[-+]?\d[\d,]*(?:\.\d+)?"
    r")",
    re.IGNORECASE,
)
# #1354: the closed structural rule for prose price claims. A number that
# follows a price-context word is an observed value only when nothing
# formula-like binds it instead. Two closed token classes decide that:
#
#   * a formula marker sitting between the price word and the number — a
#     comparison/division operator, or an indicator identifier followed by
#     digits (SMA/EMA/…/VWAP + digits; MA for the Chinese MA20 convention) —
#     turns the number into an operand of the formula, not a claimed value;
#   * an observation binder after that marker ("was", "at", 报收/收于/收报/收在)
#     re-attaches the number to the price word, so "close above SMA50 and was
#     2500" stays a claim while "close/SMA50 > 1" claims nothing.
#
# This replaces the per-phrasing denylist (a signal-value mask, an indicator-
# connective mask, …) with one syntactic distinction; the catalogue of
# phrasings can never close, a closed marker set can.
_FORMULA_MARKER_RE = re.compile(
    r"(?:>=|<=|≥|≤|>|<|/)"
    r"|\b(?:SMA|EMA|WMA|DMA|MA|RSI|MACD|ATR|ADX|CCI|OBV|KDJ|BOLL|VWAP)\d+\b",
    re.IGNORECASE | re.ASCII,
)
_OBSERVATION_BINDER_RE = re.compile(
    r"\b(?:was|were|is|are|at)\b|(?:报收|收于|收报|收在)|==|=|≈",
    re.IGNORECASE,
)
# The clause splitter does not split on the ASCII period, so "close was 210.
# In 2024 the market rallied" stays one clause and 2024 would be misread as
# the asserted price. A period/bang/question followed by whitespace and a
# sentence-start (capital, quote, or bracket) is a boundary here — but only
# in this price-claim scan, never in the global clause splitter, where it
# would tear apart "000543.SZ" and "1.5". The capital/open-bracket lookahead
# deliberately excludes abbreviations: "close approx. 2500" keeps 2500 gated.
_SENTENCE_BOUNDARY_RE = re.compile(r"[.!?]\s+(?=[A-Z(（])")

# Coefficients belong to a *closed arithmetic expression*, not to the price
# domain. Keep the scope narrow: this is not a blanket exemption for decimals
# or a line mentioning a probability beside an actual small stock price.
_WEIGHT_CONTEXT_RE = re.compile(r"概率|权重|加权|\b(?:probabilit(?:y|ies)|weights?|weighted)\b", re.IGNORECASE)
_FORMULA_RESULT_RE = re.compile(
    r"\s*(?:\*\*|__)?\s*(?:约|大约|about\b|approximately\b|approx\b\.?)?"
    r"\s*(?:\*\*|__)?\s*([-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)",
    re.IGNORECASE,
)


# Full-width enumeration commas delimit prose clauses. Paired brackets (ASCII
# or full-width ()()[]) are deliberately not separators: an explicit
# derivation such as "(8.5 - 7.9) / 2" must stay in one segment for the
# formula check, and 公司名（代码）价格 must stay in one segment so the
# unsourced-symbol gate can see the symbol with its figure (#1260).
_CLAUSE_SEPARATOR_RE = re.compile(r"[,，;；。、\n]")


# The ASCII comma both separates clauses and groups thousands, and the clause
# split ran first: "收盘价 ¥1,309.22" became a clause ending in "¥1", whose 1 was
# compared against the observed 1300.01–1363.35 range and rejected as a
# conflict. That is every price above 999 written the ordinary way, and it is
# self-contradictory — ``_NUMBER_RE`` and the float conversion below it both
# already understand grouped numbers. Only a real group is removed: a comma
# needs a digit before it and exactly three digits after.
_THOUSANDS_SEPARATOR_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")


def _split_clauses(text: str) -> list[str]:
    """Split prose into clauses without breaking a grouped number apart.

    Args:
        text: One line of candidate answer text.

    Returns:
        The clause segments, with thousands separators removed so a grouped
        price survives as one number.
    """
    normalized = _normalize_numeric_typography(text)
    # A comma inside a complete, unit-labelled technical enumeration joins
    # its periods; it does not end a price clause. Protect only spans proven by
    # the same narrow grammar the numeric masks use, never arbitrary prose.
    normalized = _TECHNICAL_WINDOW_RE.sub(
        lambda match: match.group(0).translate(str.maketrans({",": "/", "，": "/", "、": "/"})),
        normalized,
    )
    return _CLAUSE_SEPARATOR_RE.split(_THOUSANDS_SEPARATOR_RE.sub("", normalized))
_TABLE_SEPARATOR_RE = re.compile(r"^:?-{3,}:?$")

_TABLE_FIELD_ALIASES = {
    "price": "price",
    "quote": "price",
    "价格": "price",
    "报价": "price",
    "现价": "price",
    "open": "open",
    "opening": "open",
    "opening price": "open",
    "开盘": "open",
    "开盘价": "open",
    "high": "high",
    "highest": "high",
    "最高": "high",
    "最高价": "high",
    "low": "low",
    "lowest": "low",
    "最低": "low",
    "最低价": "low",
    "close": "close",
    "closing": "close",
    "closing price": "close",
    "收盘": "close",
    "收盘价": "close",
}
_DATE_HEADERS = {"date", "datetime", "trade date", "timestamp", "日期", "交易日", "时间",
                 "数据日期", "截止日期", "截至日期", "截止时点", "as-of", "as of"}
_PRICE_HEADER_DATE_RE = re.compile(r"(?<![\d./-])(?:\d{4}[-/])?\d{1,2}[-/]\d{1,2}(?![\d./-])")

# A loader's id is ASCII, but the answer follows the user's language, so a
# Chinese report names the same provider in Chinese. Demanding the ASCII id
# verbatim rejected correct prose: an answer reading "数据来源：腾讯财经" was
# reported as ``data_source_not_surfaced`` against evidence sourced from
# ``tencent``, and no rewrite short of writing the English word could pass.
_SOURCE_ALIASES = {
    "akshare": ("akshare", "ak share"),
    "baostock": ("baostock",),
    "binance": ("binance", "币安"),
    "ccxt": ("ccxt",),
    "eastmoney": ("eastmoney", "东方财富", "东财"),
    "futu": ("futu", "富途"),
    "hithink": ("hithink", "同花顺"),
    "mootdx": ("mootdx", "通达信"),
    "okx": ("okx", "欧易"),
    "pykrx": ("pykrx", "krx"),
    "sina": ("sina", "新浪"),
    "stooq": ("stooq",),
    "tencent": ("tencent", "腾讯"),
    "tushare": ("tushare",),
    "yahoo": ("yahoo", "雅虎"),
    "yfinance": ("yfinance", "yahoo", "雅虎"),
}
# "元" is how a Chinese answer writes a CNY quote, but it is also the tail of
# 港元/美元/日元, so accepting it unguarded would let an answer about a Hong Kong
# listing satisfy a CNY requirement. It counts only when no other currency's
# character owns it.
_BARE_YUAN_RE = re.compile(r"(?<![港美日欧韩台新加澳])元")
_CURRENCY_ALIASES = {
    "USD": ("usd", "us$", "美元", "美金"),
    # ¥ is how a model actually writes a CNY quote. It is the yen sign too, but
    # ``_infer_currency`` maps no venue to JPY, so nothing in this system can
    # mean yen by it; adding a JPY venue means revisiting this entry.
    "CNY": ("cny", "cnh", "rmb", "人民币", "¥", "￥"),
    "HKD": ("hkd", "hk$", "港元", "港币"),
    "KRW": ("krw", "韩元", "韩圜"),
    "INR": ("inr", "印度卢比", "卢比"),
    "CAD": ("cad", "c$", "加元", "加拿大元"),
}
_SYMBOL_HEADERS = {"symbol", "ticker", "code", "标的", "代码", "证券代码", "指数"}

# These full index names are unambiguous. An unqualified “纳指” is not:
# commentary may use it for either the Composite or the Nasdaq-100.
_INDEX_NAME_PATTERNS = {
    "^IXIC": r"(?:纳斯达克(?:综合指数|综合|综指)|纳指综合(?:指数)?|纳综指)",
    "^NDX": r"(?:纳斯达克|纳指)\s*(?:100|一百)(?:指数)?",
    "^GSPC": r"(?:标准普尔|标普)\s*(?:500|五百)(?:指数)?",
}
_INDEX_NAME_RE = {
    symbol: re.compile(pattern + r"(?!\s*(?:[A-Za-z0-9]|(?:指数)?(?:ETF|基金|期货|期权)))", re.I)
    for symbol, pattern in _INDEX_NAME_PATTERNS.items()
}


def _utc_now() -> str:
    """Return an audit-friendly UTC timestamp."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# Provider spellings that denote one instrument. Shanghai is quoted as ``.SH``
# by Eastmoney and ``.SS`` by Yahoo, A-share tools also accept an exchange
# prefix (``sh600519``), Hong Kong codes are zero-padded to five digits, and
# ccxt writes a crypto pair with a slash. Every one of these is a spelling, not
# an identity: ``_infer_venue`` and ``_infer_currency`` below already map ``.SS``
# and ``.SH`` to the same venue and the same currency. Treating them as
# different identities made ``search_symbol("600519")`` return two candidates
# for one listing, which no tie-break could resolve, so every Shanghai listing
# resolved ``ambiguous`` and no market tool could run for the rest of the run.
_EXCHANGE_PREFIXED_RE = re.compile(r"^(SH|SZ|BJ)(\d{6})$")
# The dotted form of the same idea, as the Futu connector spells it
# (``HK.00700`` / ``US.AAPL``). ``SS`` is Yahoo's Shanghai alias and folds
# onto ``SH`` exactly as the suffix spelling does.
_VENUE_PREFIXES = frozenset({"HK", "SH", "SZ", "BJ", "SS", "US"})
_US_TICKER_RE = re.compile(r"[A-Z][A-Z0-9&-]{0,19}")


def _normalize_symbol(value: Any) -> str:
    """Normalize a symbol onto one canonical identity for exact comparison.

    Args:
        value: Any provider- or model-supplied symbol spelling.

    Returns:
        The canonical spelling — uppercased, with Shanghai's ``.SS`` alias
        folded onto ``.SH``, an exchange prefix rewritten as a suffix, a Hong
        Kong code zero-padded, and a crypto pair hyphenated. A joined crypto
        pair with no separator (``BTCUSDT``) is rewritten as the dashed form
        (``BTC-USDT``) so every downstream check sees one identity. Text that
        is not a symbol is returned uppercased and otherwise untouched.
    """
    # A fiat/fiat pair is one FX instrument regardless of spelling: ``GBP/USD``
    # and ``GBPUSD`` are both ``GBPUSD=X``. Checked BEFORE the slash is
    # rewritten ("GBP/USD" -> "GBP-USD", the crypto-pair spelling), which
    # disagreed with the resolver's ``GBPUSD=X`` answer — a contradictory
    # identity that outranked every later lock and blocked all further tools.
    raw = str(value or "").strip().upper()
    fx = canonical_fx_pair(raw)
    if fx is not None:
        return fx
    symbol = raw.replace("/", "-")
    if not symbol:
        return ""

    prefixed = _EXCHANGE_PREFIXED_RE.match(symbol)
    if prefixed:
        return f"{prefixed.group(2)}.{prefixed.group(1)}"
    base, dot, suffix = symbol.rpartition(".")
    if not dot:
        # No separator at all: rewrite a joined crypto pair (``BTCUSDT``)
        # as the dashed form so the dash/slash branch and the canonical
        # regex both match. The base must be all-alpha so a numeric prefix
        # cannot collide with another numeric-code branch downstream.
        joined = _JOINED_CRYPTO_RE.fullmatch(symbol)
        if joined and not _METAL_USD_PAIR_RE.fullmatch(symbol):
            for quote in _JOINED_CRYPTO_QUOTE_SUFFIXES:
                if symbol.endswith(quote) and len(symbol) > len(quote):
                    base_part = symbol[: -len(quote)]
                    if base_part.isalpha():
                        return f"{base_part}-{quote}"
        return symbol
    # Venue-prefixed listing (Futu connector format: HK.06693 / SH.600519 /
    # SZ.000001 / US.AAPL): rewrite to the canonical suffix spelling so
    # identity matching agrees with the market-data chain (06693.HK) that
    # get_market_data uses. Shanghai's .SS alias is folded onto .SH here too,
    # the same way the suffix branch below does it.
    if base in _VENUE_PREFIXES and suffix:
        venue = "SH" if base == "SS" else base
        if venue == "US":
            if _US_TICKER_RE.fullmatch(suffix):
                return f"{suffix}.US"
        elif suffix.isdigit():
            digits = suffix.zfill(5) if venue == "HK" else suffix
            return f"{digits}.{venue}"
    if suffix == "SS":
        suffix = "SH"
    if suffix == "HK" and base.isdigit():
        base = base.zfill(5)
    return f"{base}.{suffix}"


def _symbol_from_csv_filename(stem: str) -> str | None:
    """Map a run-dir CSV stem back to a canonical project symbol.

    The bash workaround writes filesystem-safe stems: ``BYN_V.csv`` -> ``BYN.V``,
    ``PDI_TO.csv`` -> ``PDI.TO``, ``GC_F.csv`` -> ``GC=F``, ``INTC_US.csv`` ->
    ``INTC.US``. A stem without a recognized suffix (e.g. a bare US name
    ``AAPL``) maps to None because the project convention requires an explicit
    venue suffix.

    Args:
        stem: CSV filename without the ``.csv`` extension.

    Returns:
        The canonical symbol, or ``None`` when the stem has no recognizable
        venue suffix.
    """
    upper = (stem or "").strip().upper()
    if not upper:
        return None
    for raw, canonical in _CSV_FILENAME_SUFFIX_MAP:
        if upper.endswith(raw) and len(upper) > len(raw):
            return upper[: -len(raw)] + canonical
    return None


def _query_key(value: Any) -> str:
    """Normalize resolver queries into stable state-machine keys."""
    return " ".join(str(value or "").casefold().split())


def _json_object(value: Any) -> dict[str, Any] | None:
    """Parse a JSON object from a tool result when possible."""
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _is_number(value: Any) -> bool:
    """Return whether a value is a finite JSON-style number, excluding bool."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _coerce_csv_number(value: Any) -> int | float | None:
    """Coerce a CSV cell to a finite number, or return None.

    CSV readers return every cell as text (``"0.375"``), so a bare
    ``_is_number`` check would discard them all. Values that do not parse as a
    finite number (blank cells, ``-``, ``N/A``) return ``None``.
    """
    if _is_number(value):
        return value
    if isinstance(value, str):
        try:
            parsed = float(value.strip().replace(",", ""))
        except (TypeError, ValueError):
            return None
        if math.isfinite(parsed):
            return parsed
    return None


# "." is deliberately not a separator: a decimal price such as 8.5 would parse
# as month 8 day 5 and match a real trading day.
# A report writes the day as a table cell -- "08-10(一)", "08-10(周一)盘中",
# "08-10盘中" -- and the weekday or session suffix made the cell match no
# evidence row at all, so every price in that row came back
# "numeric_claim_unavailable" even though the run had fetched the bar.
_TRADING_DAY_SUFFIX = (
    r"(?:\s*[(（]\s*(?:周|星期)?[一二三四五六日天]\s*[)）])?"
    r"\s*(?:盘中|盘后|盘前|收盘|开盘|早盘|尾盘)?"
)
_YEARLESS_CLAIM_DATE_RE = re.compile(
    r"^(0?[1-9]|1[0-2])\s*[-/月]\s*(0?[1-9]|[12]\d|3[01])\s*[日号]?"
    + _TRADING_DAY_SUFFIX
    + r"$"
)
# Two-digit day alternatives are tried before a bare digit so an
# unanchored prefix match consumes the full day ("10" of "08-10(一)")
# instead of stopping at "1".
_ISO_CLAIM_DATE_PREFIX_RE = re.compile(
    r"^\s*((?:19|20)\d{2})\s*[-/]\s*(0?[1-9]|1[0-2])\s*[-/]\s*([12]\d|3[01]|0?[1-9])"
)
_YEARLESS_CLAIM_DATE_PREFIX_RE = re.compile(
    r"^\s*(0?[1-9]|1[0-2])\s*[-/月]\s*([12]\d|3[01]|0?[1-9])"
)
_ISO_TIMESTAMP_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})")


# A report highlights the newest row by bolding its date cell -- ``| **09-22** |``
# -- and the asterisks made every date matcher fail, so all four prices in that
# row came back "numeric_claim_unavailable" while the bars sat in evidence. The
# model could not see the defect, re-emitted the same bolded row after each
# recovery prompt, and the run degraded to the deterministic fallback. Emphasis
# markers carry no meaning for a date, so they are dropped before parsing.
_MD_EMPHASIS_RE = re.compile(r"[*_`~]+")


def _strip_emphasis(text: str) -> str:
    """Drop Markdown emphasis markers so a decorated date cell still parses."""
    return _MD_EMPHASIS_RE.sub("", text or "").strip()


def _claim_date_tuple(date_value: str) -> tuple[int, int] | None:
    """Extract the (month, day) named by a report-style date cell.

    Reports routinely annotate a trading day: the date column reads
    ``08-10(一)``, ``08-10(周一)盘中`` or ``08-10盘中`` rather than the bare
    ``08-10`` the strict full-cell matchers accept. Any leading month-day (or
    full ISO date) prefix is therefore accepted so such a claim still compares
    against the matching evidence row instead of being reported as
    unevidenced. Markdown emphasis around the cell (``**09-22**``) is dropped
    first: a bolded date is how a report highlights its newest row, and the
    asterisks otherwise made the whole row's prices look unevidenced.

    Args:
        date_value: Date cell as written in the answer.

    Returns:
        The (month, day) tuple, or None when no date prefix is present.
    """
    claim = _strip_emphasis(date_value)
    match = _YEARLESS_CLAIM_DATE_RE.match(claim)
    if match:
        return (int(match.group(1)), int(match.group(2)))
    match = _ISO_CLAIM_DATE_PREFIX_RE.match(claim)
    if match:
        return (int(match.group(2)), int(match.group(3)))
    match = _YEARLESS_CLAIM_DATE_PREFIX_RE.match(claim)
    if match:
        return (int(match.group(1)), int(match.group(2)))
    return None


def _timestamp_matches_claim_date(timestamp: str, date_value: str) -> bool:
    """Match an evidence timestamp against the date cell of a claim.

    The comparison used to be ``timestamp.startswith(date_value)``, which can
    only succeed when the answer repeats the year. A table whose date column
    reads ``08-05`` — the ordinary way a report writes a trading day — matched
    nothing, so every cell in the row was reported as having no supporting
    evidence while that evidence sat right there (#983: 79 such rejections in
    one run, every value inside the observed range).

    A year-less date is matched on month and day, and a date cell may carry
    weekday or intraday annotations (``08-10(一)``, ``08-10盘中``). An explicit
    year must match too; it must never fall back to a different year's data.

    Args:
        timestamp: Evidence timestamp, normally ISO ``YYYY-MM-DD``.
        date_value: Date cell as written in the answer.

    Returns:
        True when the timestamp denotes the day the claim names.
    """
    stamp = (timestamp or "").strip()
    claim = _strip_emphasis(date_value)
    if not stamp or not claim:
        return False
    iso = _ISO_TIMESTAMP_RE.match(stamp)
    if not iso:
        return False
    dated = _ISO_CLAIM_DATE_PREFIX_RE.match(claim) or re.match(
        r"^((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?", claim
    )
    if dated:
        return tuple(map(int, dated.groups())) == tuple(map(int, iso.groups()))
    claim_tuple = _claim_date_tuple(claim)
    if claim_tuple is None or not iso:
        return False
    return (int(iso.group(2)), int(iso.group(3))) == claim_tuple


def _price_field_for_path(path: str) -> str | None:
    """Map a generic evidence JSON path to a canonical price field.

    Args:
        path: Recorded evidence field, e.g. ``"data.quote[0].last_price"``.

    Returns:
        The matching member of ``_PRICE_FIELDS``, or ``None`` when the leaf is
        not an unambiguous quote field.
    """
    leaf = str(path or "").rsplit(".", 1)[-1]
    leaf = re.sub(r"\[\d+\]$", "", leaf).strip().casefold()
    return _GENERIC_PRICE_FIELD_ALIASES.get(leaf)


def _option_underlying_price_field(path: str) -> str | None:
    """An option-chain premium/strike cannot evidence the underlying quote.

    The current chain tool returns contracts only. Retain support for explicitly
    labelled underlying quote envelopes without accepting unlabelled `price`
    leaves or a contract's nested quote as a spot price.
    """
    parts = [re.sub(r"\[\d+\]", "", part).casefold() for part in str(path).split(".")]
    if any(part in {"calls", "puts", "options", "contracts", "contract"} for part in parts):
        return None
    leaf = parts[-1]
    if leaf in {"underlying_price", "underlyingprice", "underlying_spot"}:
        return "price"
    if not any(part in {"quote", "underlying", "underlying_quote"} for part in parts[:-1]):
        return None
    if leaf in {"regularmarketprice", "regular_market_price"}:
        return "price"
    return _price_field_for_path(path)


def _metric_kind_for_path(path: str) -> str | None:
    """Map an evidence JSON path to an analysis metric kind."""
    leaf = re.sub(r"\[\d+\]$", "", str(path or "").rsplit(".", 1)[-1])
    leaf = leaf.strip().casefold()
    kind = _ANALYSIS_KIND_ALIASES.get(leaf)
    if kind is not None:
        return kind
    # Compound leaves name the kind as a token ("reported_annualized_return",
    # "strategy_max_drawdown"). #1338 review: matching only the verbatim alias
    # table makes every other spelling silently ungroundable. Scan from the
    # right — English compounds put the head noun last, so "return_vol"
    # resolves to vol, never to return.
    tokens = [token for token in re.split(r"[_.]", leaf) if token]
    for size in (2, 1):
        for start in range(len(tokens) - size, -1, -1):
            kind = _ANALYSIS_KIND_ALIASES.get("_".join(tokens[start : start + size]))
            if kind is not None:
                return kind
    return _metric_kind_for_text(path)


def _metric_kind_for_text(text: str) -> str | None:
    """Return the analysis metric kind named in a claim or header."""
    yield_matches = _bond_yield_spans(text)
    # Remove only the recognized yield phrase. An independent claim such as
    # "美债收益率 4.9%，策略年化收益 30%" must retain its return gate.
    metric_text = _NEGATED_METRIC_TYPE_RE.sub(lambda match: " " * len(match.group(0)), text)
    metric_text = _ACCOUNTING_METRIC_RE.sub(lambda match: " " * len(match.group(0)), metric_text)
    for start, end in yield_matches:
        metric_text = metric_text[:start] + " " * (end - start) + metric_text[end:]
    for pattern, kind in _ANALYSIS_KIND_PATTERNS:
        if pattern.search(metric_text):
            return kind
    return "yield" if yield_matches else None


def _metric_measurements(
    text: str, inherited_kind: str | None = None, *, yield_symbol: str | None = None,
) -> list[tuple[str, str]]:
    """Bind each measured number to its local named metric, not a whole row.

    Technical indicator names are boundaries, not exemptions for an adjacent
    return/volatility claim. They are outside this performance-metric gate; this helper only prevents
    an RSI from being relabelled as a Treasury yield, not certify that RSI.
    """
    if inherited_kind and _annualized_value(text):
        return [(inherited_kind, match.group(0).replace(" ", "").replace(",", ""))
                for match in _MEASURE_NUMBER_RE.finditer(text)]
    masked = text
    for pattern in (_LOCALIZED_DATE_RE, _DATE_RE, _SHORT_DATE_RE, _DASH_DATE_RE):
        masked = pattern.sub(lambda match: " " * len(match.group(0)), masked)
    markers = [(start, end, "yield") for start, end in _bond_yield_spans(text, yield_symbol)]
    markers += [(match.start(), match.end(), "other") for match in _NEGATED_METRIC_TYPE_RE.finditer(text)]
    markers += [(match.start(), match.end(), "other") for match in _ACCOUNTING_METRIC_RE.finditer(text)]
    markers += [(match.start(), match.end(), "other") for match in _OTHER_METRIC_MARKER_RE.finditer(text)]
    for pattern, kind in _ANALYSIS_KIND_PATTERNS:
        markers += [(match.start(), match.end(), kind) for match in pattern.finditer(text)]
    ordered = []
    for marker in sorted(markers, key=lambda value: (value[0], -(value[1] - value[0]))):
        if not ordered or marker[0] >= ordered[-1][1]:
            ordered.append(marker)
    measurements = []
    for match in _MEASURE_NUMBER_RE.finditer(masked):
        if any(start <= match.start() < end for start, end, _ in ordered):
            continue
        preceding = [marker for marker in ordered if marker[1] <= match.start()]
        kind = preceding[-1][2] if preceding else inherited_kind
        if not preceding and ordered:
            # Value-first metric fragments, e.g. "30.3% 年化". A number in
            # ordinary prose before a later metric word does not belong to it.
            between = text[match.end():ordered[0][0]]
            prefix = text[:match.start()]
            if ordered[0][0] >= match.end() and not re.sub(r"[\s*`_:：()（）]", "", between + prefix):
                kind = ordered[0][2]
            elif inherited_kind is None:
                kind = None
        if kind == "probability" and preceding and _probability_describes_price(text, preceding[-1], match):
            continue
        if kind and kind != "other":
            measurements.append((kind, match.group(0).replace(" ", "").replace(",", "")))
    return measurements


def _probability_describes_price(
    text: str, marker: tuple[int, int, str], number: re.Match[str],
) -> bool:
    """Separate price levels following a likelihood adverb from probability estimates."""
    if number.group().rstrip().endswith(("%", "％")):
        return False
    start, end, _ = marker
    # A currency amount already has a type. The price validator still checks it.
    if re.match(_PRICE_CURRENCY_SUFFIX, text[number.end():].lstrip()) or re.search(r"[$¥￥€£]\s*$", text[:number.start()]):
        return True
    # Likelihood adverbs qualify a price move. Keep bare probabilities and
    # their ranges (including the extrema 最大概率 and 最小概率) measurable.
    if not re.search(r"(?<!最)[大小高低]\s*$|\b(?:high|low)\s+$", text[:start], re.I):
        return False
    between = text[end:number.start()]
    if _PRICE_CONTEXT_RE.search(between):
        return True
    return bool(_PRICE_CONTEXT_RE.search(text[:start]) and re.search(
        r"(?:从|到|至|在|站上|突破|跌破|上探|下探|\b(?:from|to|at))[\s*~约]*$", between, re.I,
    ))


def _metric_row_label(text: str) -> bool:
    """Only a label-only cell may lend its kind to an adjacent value cell."""
    return (len(_split_clauses(text)) == 1 and not _METRIC_NARRATIVE_RE.search(text)
            and not _MEASURE_NUMBER_RE.search(_DATE_RE.sub("", text)))


def _annualized_value(text: str) -> bool:
    """A numeric cell with only an annualization modifier has no own kind."""
    if not _MEASURE_NUMBER_RE.search(text):
        return False
    rest = _MEASURE_NUMBER_RE.sub("", text)
    rest = re.sub(r"[\s*`_:：()（）]", "", rest).casefold()
    return rest in {"年化", "annualized", "annualised"}


def _scan_symbols(text: str) -> set[str]:
    """Return the canonical symbols written anywhere in a blob of text."""
    return {
        _normalize_symbol(match.group(0))
        for match in _CANONICAL_SYMBOL_RE.finditer(text or "")
    }


def _infer_venue(symbol: str) -> str | None:
    """Infer a coarse venue from a project symbol."""
    upper = _normalize_symbol(symbol)
    suffixes = {
        ".US": "us",
        ".SH": "shanghai",
        ".SZ": "shenzhen",
        ".BJ": "beijing",
        ".HK": "hong_kong",
        ".KS": "kospi",
        ".KQ": "kosdaq",
        ".NS": "nse",
        ".BO": "bse",
        ".FX": "forex",
        ".TO": "toronto",
        ".V": "tsx_venture",
    }
    for suffix, venue in suffixes.items():
        if upper.endswith(suffix):
            return venue
    # Yahoo's continuous-front-month futures notation (GC=F, CL=F, SI=F, ...).
    # The exchange category is the venue class. The engine and the
    # correlation helper mirror this pattern; this is the third copy.
    if upper.endswith("=F"):
        return "futures"
    # Yahoo's forex notation (XAUUSD=X, EURUSD=X) is FX.
    if re.match(r"^[A-Z]{6}=X$", upper):
        return "forex"
    # Bare 6-character precious-metal / FX symbols. The whitelist is
    # ISO 4217 metals + G10 currencies; it intentionally does NOT include
    # any US-equity prefix. Mirroring the engine ``_MARKET_PATTERNS``.
    if re.match(
        r"^(?:XAU|XAG|XPT|XPD|EUR|GBP|JPY|CHF|CAD|AUD|NZD|USD)[A-Z]{3}$",
        upper,
    ):
        return "forex"
    # Dashed / slashed symbols are NOT categorically crypto: a USD quote is
    # crypto only on a whitelisted base (``_CRYPTO_USD_BASES``), so
    # ``XAU-USD`` / ``EUR-USD`` / ``GBP-USD`` are forex. Without this guard a
    # spot-gold pair surfaced as a crypto-or-fx hybrid in the runtime
    # registry, contradicting the engine classifier that already routes it to
    # ``forex`` (#1280).
    if "-" in upper or "/" in upper:
        base, _, quote = (
            upper.partition("-") if "-" in upper else upper.partition("/")
        )
        if quote in _CRYPTO_QUOTE_ASSETS:
            return "crypto_or_fx"
        if quote == "USD" and base in _CRYPTO_USD_BASES:
            return "crypto_or_fx"
        # A hyphen in an exchange-qualified listing is not a currency pair.
        if quote in FIAT_CODES:
            return "forex"
    return None


def _infer_currency(symbol: str) -> str | None:
    """Infer quote currency without performing an implicit conversion."""
    upper = _normalize_symbol(symbol)
    suffixes = {
        ".US": "USD",
        ".SH": "CNY",
        ".SZ": "CNY",
        ".BJ": "CNY",
        ".HK": "HKD",
        ".KS": "KRW",
        ".KQ": "KRW",
        ".NS": "INR",
        ".BO": "INR",
        ".TO": "CAD",
        ".V": "CAD",
    }
    for suffix, currency in suffixes.items():
        if upper.endswith(suffix):
            return currency
    for separator in ("-", "/"):
        if separator in upper:
            base, quote = upper.rsplit(separator, 1)
            if (re.fullmatch(r"[A-Z0-9]{2,15}", base)
                    and quote in FIAT_CODES | _CRYPTO_QUOTE_ASSETS):
                return quote
    if upper.endswith("=X"):
        pair = upper[:-2]
        if len(pair) == 6:
            return pair[3:6]
    return None


def _infer_instrument_type(symbol: str, candidate_type: Any = None) -> str:
    """Normalize provider types into the identity contract."""
    raw = str(candidate_type or "").strip().casefold()
    if "fund" in raw or "etf" in raw or "trust" in raw:
        return "fund"
    if "crypto" in raw:
        return "crypto"
    if "future" in raw:
        return "future"
    if "option" in raw:
        return "option"
    if "forex" in raw or raw == "currency":
        return "forex"
    if "index" in raw:
        return "index"
    upper = _normalize_symbol(symbol)
    if upper.endswith("=F"):
        return "future"
    if upper.endswith(".FX"):
        return "forex"
    # Yahoo's continuous-front-month futures notation (GC=F, CL=F, ...).
    # Mirrors the engine ``_MARKET_PATTERNS`` and the correlation helper.
    if re.match(r"^[A-Z]{2,5}=F$", upper):
        return "future"
    # Yahoo's forex notation (XAUUSD=X, EURUSD=X).
    if re.match(r"^[A-Z]{6}=X$", upper):
        return "forex"
    # Bare 6-character precious-metal / FX symbols (whitelist).
    if re.match(
        r"^(?:XAU|XAG|XPT|XPD|EUR|GBP|JPY|CHF|CAD|AUD|NZD|USD)[A-Z]{3}$",
        upper,
    ):
        return "forex"
    # Dashed / slashed symbols: crypto only when the quote leg is a
    # stablecoin OR the base is in the USD-whitelist. The whitelist
    # mirrors ``_canonical_crypto_pair`` in
    # ``src.tools.symbol_search_tool``. ``XAU-USD`` / ``EUR-USD`` /
    # ``GBP-USD`` are NOT crypto and resolve as ``forex`` (the per-pair
    # engine classifier decides the final market downstream).
    if "-" in upper or "/" in upper:
        base, _, quote = (
            upper.partition("-") if "-" in upper else upper.partition("/")
        )
        if quote in _CRYPTO_QUOTE_ASSETS:
            return "crypto"
        if quote == "USD" and base in _CRYPTO_USD_BASES:
            return "crypto"
        if quote in FIAT_CODES:
            return "forex"
    if upper.startswith("^"):
        return "index"
    return "listed_security"


@dataclass(frozen=True)
class IdentityRecord:
    """One versioned entity-to-instrument resolution result."""

    query: str
    status: str
    symbol: str | None = None
    venue: str | None = None
    instrument_type: str | None = None
    currency: str | None = None
    source_tool_call_id: str | None = None
    source: list[str] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    resolution_constraints: list[dict[str, Any]] = field(default_factory=list)
    version: int = 1
    updated_at: str = field(default_factory=_utc_now)


@dataclass(frozen=True)
class _ScopedPriceText:
    text: str
    symbol: str | None = None
    has_subject: bool = False
    field: str | None = None
    date: str | None = None


@dataclass(frozen=True)
class EvidenceRecord:
    """One observed, unavailable, or derived numeric evidence item."""

    call_id: str
    tool: str
    symbol: str | None
    source: str
    timestamp: str | None
    field: str
    value: int | float | None
    status: str
    currency: str | None = None
    venue: str | None = None
    currency_conversion: str | None = None


@dataclass(frozen=True)
class ToolAuthorization:
    """Deterministic decision made before a tool starts."""

    allowed: bool
    error_code: str | None = None
    message: str | None = None
    symbols: tuple[str, ...] = ()

    def error_payload(self, tool_name: str, identity: Mapping[str, Any]) -> str:
        """Render a blocked tool call as a normal structured error result."""
        return json.dumps(
            {
                "status": "error",
                "error_code": self.error_code or "identity_gate_blocked",
                "tool": tool_name,
                "message": self.message or "Tool call blocked by identity gate",
                "symbols": list(self.symbols),
                "identity": dict(identity),
                "required_action": (
                    "Call search_symbol in a separate assistant tool turn, wait for "
                    "its result, then reuse the exact locked symbol and venue. If the "
                    "resolver answers with a shortlist rather than one instrument, "
                    "show the candidates and ask the user which one to use — narrowing "
                    "the query again will not turn a genuine dual listing into one."
                ),
            },
            ensure_ascii=False,
        )


@dataclass(frozen=True)
class ValidationResult:
    """Final-answer grounding decision."""

    valid: bool
    issues: list[dict[str, Any]] = field(default_factory=list)
    rendered_answer: str | None = None


class GroundingLedger:
    """Run-scoped identity state machine and evidence ledger."""

    def __init__(
        self,
        *,
        run_dir: Path,
        user_message: str,
        history: Sequence[Mapping[str, Any]] | None = None,
        contextual_identity_constraints: bool = True,
    ) -> None:
        """Create a ledger and seed only authoritative prior identities.

        Args:
            run_dir: Active run directory.
            user_message: Current user request.
            history: Optional prior message history. It remains available to
                the model. Only explicit constraints whose clause names the
                current resolver subject may carry forward; stale global
                instructions cannot authorize a new subject.
            contextual_identity_constraints: Whether explicit market words in
                the original conversation may narrow resolver candidates.
        """
        self.run_dir = Path(run_dir)
        self.user_message = user_message
        self._contextual_identity_constraints = contextual_identity_constraints
        self._pages = RequestedPages(user_message)
        self._request_time = datetime.now(timezone.utc)
        self._daily_bar_calls: set[str] = set()
        self.resolution_context = ResolutionContext.from_messages(
            user_message,
            history,
            enabled=contextual_identity_constraints,
        )
        self._identities: dict[str, IdentityRecord] = {}
        self._evidence: list[EvidenceRecord] = []
        self._tool_failures: list[dict[str, Any]] = []
        self._analysis_completed: list[dict[str, Any]] = []
        self._completed_team_report: dict[str, str] | None = None
        self._team_requested = False
        self._team_verdict_excerpt = ""
        self._team_inventory: list[dict] = []
        self._pending_team_quotes: list[tuple[str, dict]] = []
        self._reported_deal_prices: dict[tuple[str, str], set[Decimal]] = {}
        self._analysis_metrics: list[dict[str, Any]] = []
        self._validations: list[dict[str, Any]] = []
        self._historical_observations: list[dict[str, str]] = []
        self._recovery_rounds = 0
        self._symbol_resolution_attempts = 0
        self._price_evidence_attempts = 0
        self._ingested_csvs: set[str] = set()
        self._identity_required = bool(_ACTIONABLE_MARKET_RE.search(user_message))
        self._buffer_output = self._identity_required
        # Every instrument this run is entitled to write about: the ones the
        # user named, plus the ones a succeeding tool call passed in or returned.
        self._session_symbols: set[str] = _scan_symbols(user_message)
        # Bare tickers a succeeding call passed in, e.g. "AAPL" for the nine
        # tools whose contract is a bare US ticker. "AAPL.US" in the answer then
        # names an instrument the run really handled.
        self._session_symbol_roots: set[str] = set()

        self._seed_symbols(user_message, source="user_message")
        self.persist()

    def add_user_input(self, text: str, history: Sequence[Mapping[str, Any]]) -> None:
        """Apply a delivered correction without converting chat text into market evidence."""
        self.resolution_context = ResolutionContext.from_messages(
            text, history, enabled=self._contextual_identity_constraints,
        )
        self.user_message += "\n" + text
        self._pages.add_request(text)
        if _ACTIONABLE_MARKET_RE.search(text):
            self._identity_required = self._buffer_output = True
        self._session_symbols.update(_scan_symbols(text))
        self._seed_symbols(text, source="user_message")
        self.persist()

    def ingest_background_observations(self, observations: Sequence[Any]) -> bool:
        """Record host-delivered results without authorizing new instruments."""
        from src.agent.recovery_evidence import PriorToolObservation

        has_results = False
        for item in observations:
            if (not isinstance(item, PriorToolObservation) or not isinstance(item.result, str)
                    or not item.result.strip() or item.tool in {_RESOLVER_TOOL, "run_swarm"}):
                continue
            # Even a result outside today's symbol scope is real background
            # work, but only a matching one can support a quantitative claim.
            has_results = True
            if item.success:
                allowed = self.authorized_symbols
                requested = self._extract_symbol_arguments(item.arguments)
                if any(not self._match_authorized_symbol(symbol, allowed) for symbol in requested):
                    continue
                if item.tool == "get_market_data":
                    payload = receipt_bars(_json_object(item.result) or {}, item.arguments.get("codes"))
                    symbols = {_normalize_symbol(key) for key in payload if not key.startswith("_")}
                    if not symbols or not symbols.issubset(allowed.intersection(requested)):
                        continue
            self.ingest_tool_result(
                tool_name=item.tool, arguments=item.arguments, result=item.result,
                call_id=item.call_id, success=item.success, background=True,
            )
        return has_results

    def restore_prior_observations(self, observations: Sequence[Any]) -> tuple[Any, ...]:
        """Replay a server-only side channel for the explicitly same instrument.

        Plain history, handoff prose, and a user's claim to have locked an
        identity never call this path. An unqualified continuation is left
        conservative: name the earlier instrument to reuse its observations.
        The original data timestamps survive replay and are never refreshed.
        """
        from src.agent.recovery_evidence import PriorToolObservation

        observations = tuple(item for item in observations if isinstance(item, PriorToolObservation))
        explicit_mentions = _scan_symbols(self.user_message)
        switches = list(re.finditer(r"改看|改为|换成|换到|更换为|\b(?:instead|switch to)\b",
                                    self.user_message, re.IGNORECASE))
        after_switch = switches[-1].end() if switches else 0
        explicit: set[str] = set()
        for match in _CANONICAL_SYMBOL_RE.finditer(self.user_message):
            prefix = self.user_message[max(0, match.start() - 50):match.start()]
            negated = re.search(r"(?:不要|不再|别|排除|忽略|而非|\bnot\b|\bexclude\b)[^，,;；。\n]{0,30}$",
                                prefix, re.IGNORECASE)
            if match.start() >= after_switch and not negated:
                explicit.add(_normalize_symbol(match.group(0)))
        allowed = set(explicit)
        current_context = ResolutionContext.from_messages(self.user_message)

        def names_subject(name: str) -> bool:
            # A name is weaker than a canonical ticker. Require a standalone
            # mention and refuse replacement/negation instructions rather than
            # guessing whether the old listing remains the subject.
            if re.search(r"不要|不再|别再|改看|改为|换成|换到|更换|\b(?:not|instead|rather|switch)\b",
                         self.user_message, re.IGNORECASE):
                return False
            return bool(name and re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)",
                                           self.user_message, re.IGNORECASE))

        def market_matches(symbol: str, query: str) -> bool:
            markets = {constraint.value for constraint in current_context.constraints_for(query)
                       if constraint.dimension == "market"}
            return not markets or candidate_market({"symbol": symbol}) in markets

        allowed = {symbol for symbol in allowed if market_matches(symbol, symbol)}
        accepted: list[PriorToolObservation] = []
        latest_resolutions = {
            _query_key(str(item.arguments.get("query") or "")): item
            for item in observations if item.tool == _RESOLVER_TOOL
        }
        # Re-run the normal resolver decision instead of copying a stored
        # `locked` flag; new market constraints still have to agree.
        for item in observations:
            if item.tool != _RESOLVER_TOOL or not item.success:
                continue
            if latest_resolutions.get(_query_key(str(item.arguments.get("query") or ""))) is not item:
                continue
            payload = _json_object(item.result) or {}
            data = payload.get("data")
            if not isinstance(data, dict) or payload.get("ok") is not True:
                continue
            query = str(data.get("query") or item.arguments.get("query") or "")
            candidates = data.get("candidates")
            if not isinstance(candidates, list) or not all(isinstance(row, dict) for row in candidates):
                continue
            if data.get("unresolved_truncation"):
                continue
            chosen = self._choose_candidate(query, candidates)
            if chosen is None:
                continue
            if payload.get("_require_exact_identity") and not exact_candidate_match(query, chosen):
                continue
            symbol = _normalize_symbol(chosen.get("symbol"))
            name = str(chosen.get("name") or "").strip()
            same_subject = symbol in explicit if explicit_mentions else names_subject(name)
            if not same_subject or not market_matches(symbol, query):
                continue
            # An exact resolver query may select one of several candidates.
            # Restore only that verified selection, never unrelated candidates.
            scoped_payload = {**payload, "data": {**data, "candidates": [chosen], "count": 1}}
            scoped_payload["_recovery_scope"] = "Only the previously selected, currently named instrument."
            item = replace(item, result=json.dumps(scoped_payload, ensure_ascii=False))
            if not _scan_symbols(item.result).issubset({symbol}):
                continue
            self.ingest_tool_result(tool_name=item.tool, arguments=item.arguments, result=item.result,
                                    call_id=item.call_id, success=True)
            if symbol not in self.authorized_symbols:
                continue
            allowed.add(symbol)
            self._identity_required = self._buffer_output = True
            # Identity audit time is the original successful observation.
            for key, identity in list(self._identities.items()):
                if identity.source_tool_call_id == item.call_id:
                    self._identities[key] = replace(identity, updated_at=item.observed_at)
            accepted.append(item)

        for item in observations:
            if item.tool == _RESOLVER_TOOL:
                continue
            symbols = {
                self._match_authorized_symbol(_normalize_symbol(symbol), allowed) or _normalize_symbol(symbol)
                for symbol in self._extract_symbol_arguments(item.arguments)
            }
            # Non-symbol calculations cannot prove which instrument they used.
            # Multi-instrument results cannot authorize unrelated instruments.
            if not symbols or not symbols.issubset(allowed):
                continue
            payload = _json_object(item.result)
            if item.tool == "get_market_data" and payload is not None:
                payload = receipt_bars(payload, item.arguments.get("codes"))
                scoped_payload = {
                    key: value for key, value in payload.items()
                    if not str(key).startswith("_") and _normalize_symbol(key) in symbols
                }
                if isinstance(payload.get("_provenance"), dict):
                    scoped_payload["_provenance"] = {
                        key: value for key, value in payload["_provenance"].items()
                        if _normalize_symbol(key) in symbols
                    }
                if isinstance(payload.get("_unresolved"), list):
                    scoped_payload["_unresolved"] = [
                        symbol for symbol in payload["_unresolved"] if _normalize_symbol(symbol) in symbols
                    ]
                item = replace(item, result=json.dumps(scoped_payload, ensure_ascii=False))
            # Generic tool schemas vary. Refuse a mixed-instrument response
            # rather than binding its other instrument's numbers to this one.
            if not _scan_symbols(item.result).issubset(symbols):
                continue
            self.ingest_tool_result(tool_name=item.tool, arguments=item.arguments, result=item.result,
                                    call_id=item.call_id, success=item.success)
            accepted.append(item)
        self._historical_observations = [
            {"call_id": item.call_id, "attempt_id": item.attempt_id, "observed_at": item.observed_at}
            for item in accepted
        ]
        self.persist()
        return tuple(accepted)

    @property
    def authorized_symbols(self) -> set[str]:
        """Return exact symbols locked before the next tool batch."""
        return {
            record.symbol
            for record in self._identities.values()
            if record.status == "locked" and record.symbol
        }

    @property
    def identity_status(self) -> str:
        """Return the aggregate first-class identity state.

        ``conflicting`` is the only state that outranks a successful lock: two
        sources contradicting each other about one query is a fact about the
        data, not a gap in it. Every other blocking state means "not known
        yet", and a side query that failed, went unanswered, or returned a
        shortlist must not retract an identity the run did lock — one flaky
        resolver call otherwise poisons every remaining answer in the session,
        with no path back. Per-symbol safety does not depend on this aggregate:
        a consumer still has to match a locked symbol in
        :meth:`_match_authorized_symbol` before it may run.
        """
        records = list(self._identities.values())
        if not records:
            return "unresolved" if self._identity_required else "not_required"
        statuses = {record.status for record in records}
        if "conflicting" in statuses:
            return "conflicting"
        if "locked" in statuses:
            return "locked"
        for blocking in ("ambiguous", "invalidated", "unresolved"):
            if blocking in statuses:
                return blocking
        if "not_found" in statuses:
            return "not_found"
        return "unresolved"

    @property
    def should_buffer_output(self) -> bool:
        """Return whether unverified model prose must be hidden from live sinks."""
        return self._buffer_output or bool(self._evidence)

    @property
    def validation_count(self) -> int:
        """Return the number of final drafts checked so far."""
        return len(self._validations)

    def identity_summary(self) -> dict[str, Any]:
        """Return compact identity state for traces and tool errors."""
        return {
            "status": self.identity_status,
            "authorized_symbols": sorted(self.authorized_symbols),
            "records": [asdict(record) for record in self._identities.values()],
            "recovery": self.recovery_summary(),
        }

    def resolution_for_query(self, query: str) -> IdentityRecord | None:
        """Return the current decision for this resolver query."""
        return self._identities.get(_query_key(query))

    def confirmed_market_symbol(self, value: str) -> str | None:
        """Find the canonical symbol a provider confirmed for a read argument."""
        matched = self._match_authorized_symbol(value, self.authorized_symbols)
        if matched:
            return matched
        record = self.resolution_for_query(value)
        if record and record.status == "locked" and record.symbol:
            if any(_normalize_symbol(row.get("symbol")) == record.symbol and exact_candidate_match(value, row)
                   for row in record.candidates):
                return record.symbol
        return None

    def requires_market_lookup(self, value: str) -> bool:
        """A missing independent instrument may be looked up once per run.

        A model-suggested candidate from a pending user shortlist, or an
        alternate venue of an existing lock, needs an explicit resolution.
        """
        if self.resolution_for_query(value) or self.confirmed_market_symbol(value):
            return False
        symbol = _normalize_symbol(value)
        if self._venue_mismatch_hints(symbol, self.authorized_symbols):
            return False
        return not any(
            record.status in {"ambiguous", "conflicting"}
            and any(_normalize_symbol(row.get("symbol")) == symbol for row in record.candidates)
            for record in self._identities.values()
        )

    def recovery_summary(self) -> dict[str, Any]:
        """Return bounded-recovery budget state for traces and the artifact."""
        return {
            "rounds": self._recovery_rounds,
            "max_rounds": MAX_GROUNDING_RECOVERY_ROUNDS,
            "symbol_resolution_attempts": self._symbol_resolution_attempts,
            "max_symbol_resolution_attempts": MAX_SYMBOL_RESOLUTION_ATTEMPTS,
            "price_evidence_attempts": self._price_evidence_attempts,
            "max_price_evidence_attempts": MAX_PRICE_EVIDENCE_ATTEMPTS,
        }

    def authorize_tool_call(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        batch_authorized_symbols: Iterable[str],
        call_id: str,
        batch_identity_status: str | None = None,
    ) -> ToolAuthorization:
        """Authorize against identity state frozen before the whole LLM batch.

        Args:
            tool_name: Requested tool.
            arguments: Model-supplied arguments.
            batch_authorized_symbols: Snapshot taken before processing any call
                from this assistant response.
            call_id: Provider tool-call identity.
            batch_identity_status: Aggregate identity status from the same
                pre-batch snapshot. Defaults to the current state for direct
                callers outside the Agent loop.

        Returns:
            An allow/block decision. Resolver calls are allowed but their result
            cannot affect another call in this same batch.
        """
        if tool_name == _RESOLVER_TOOL:
            self._identity_required = True
            self._buffer_output = True
            self._begin_resolution(str(arguments.get("query") or ""), call_id)
            return ToolAuthorization(allowed=True)

        if self._is_private_company_skill(tool_name, arguments):
            return self._authorize_private_company_skill()

        if tool_name == "load_skill" and self._identity_required:
            frozen_status = batch_identity_status or self.identity_status
            if frozen_status in _RESOLUTION_INCOMPLETE_STATUSES:
                return ToolAuthorization(
                    allowed=False,
                    error_code="identity_required",
                    message=(
                        "Market-sensitive workflow selection is blocked while instrument "
                        "resolution is in flight or contradicted; a resolver result from "
                        "this same batch cannot be consumed."
                    ),
                )
            return ToolAuthorization(allowed=True)

        symbols = tuple(self._extract_symbol_arguments(arguments))
        if not symbols:
            return ToolAuthorization(allowed=True)

        self._identity_required = True
        self._buffer_output = True
        authorized = {_normalize_symbol(item) for item in batch_authorized_symbols}
        frozen_status = batch_identity_status or self.identity_status
        if frozen_status != "locked" or not authorized:
            return ToolAuthorization(
                allowed=False,
                error_code=(
                    "identity_conflict"
                    if frozen_status in {"ambiguous", "conflicting", "invalidated"}
                    else "identity_required"
                ),
                message=(
                    "A canonical, non-conflicting identity was not locked before this "
                    "assistant tool-call batch started. A resolver result from this same "
                    "batch cannot be consumed."
                ),
                symbols=symbols,
            )

        mismatched = tuple(
            symbol
            for symbol in symbols
            if self._match_authorized_symbol(symbol, authorized) is None
        )
        if mismatched:
            message = (
                "Consumer symbol/venue differs from the locked resolver identity; "
                "silent suffix or exchange rewrites are forbidden."
            )
            hints = [
                hint
                for symbol in mismatched
                for hint in self._venue_mismatch_hints(symbol, authorized)
            ]
            if hints:
                message += " " + " ".join(hints)
            return ToolAuthorization(
                allowed=False,
                error_code="identity_mismatch",
                message=message,
                symbols=mismatched,
            )
        return ToolAuthorization(allowed=True, symbols=symbols)

    def partition_market_codes(self, codes: Any, locked: set[str]) -> tuple[list[str], list[str]]:
        """Split a multi-code read on the pre-batch locks, preserving requested spellings."""
        ready: list[str] = []
        deferred: list[str] = []
        if not isinstance(codes, list) or len(codes) < 2:
            return ready, deferred
        for code in codes:
            if not isinstance(code, str) or not code.strip():
                return [], []  # Leave malformed input to the normal validation path.
            if self._match_authorized_symbol(code, locked):
                ready.append(code)
            else:
                deferred.append(code)
        return ready, deferred

    @staticmethod
    def _venue_mismatch_hints(
        requested_symbol: str,
        authorized_symbols: Iterable[str],
    ) -> list[str]:
        """Turn a same-issuer venue mismatch into an actionable resolver hint.

        ``BLDP.US`` against a locked ``BLDP.TO`` is not a typo of one identity;
        it is a second listing of the same company that was never resolved.
        Naming the exact ``search_symbol`` query keeps the model from retrying
        the identical unauthorized call. A bare ticker that collides with
        several locked venues gets a "use the full suffix" hint instead.
        """
        requested = _normalize_symbol(requested_symbol)
        authorized = {_normalize_symbol(item) for item in authorized_symbols}
        if "." in requested:
            base = requested.rsplit(".", 1)[0]
            same_issuer = sorted(
                item
                for item in authorized
                if "." in item and item.rsplit(".", 1)[0] == base
            )
            if same_issuer:
                return [
                    f"[{requested_symbol} is a second venue of {', '.join(same_issuer)}; "
                    f"call search_symbol('{requested_symbol}') in a separate turn "
                    f"before querying it.]"
                ]
            return []
        matches = sorted(
            item
            for item in authorized
            if "." in item and item.rsplit(".", 1)[0] == requested
        )
        if len(matches) > 1:
            return [
                f"[{requested_symbol} matches multiple locked identities "
                f"({', '.join(matches)}); use the full venue-suffixed symbol.]"
            ]
        return []

    @staticmethod
    def _match_authorized_symbol(
        requested_symbol: str,
        authorized_symbols: Iterable[str],
    ) -> str | None:
        """Map a consumer argument to one unique locked canonical symbol.

        Both sides are canonicalized first, so a provider alias (``600519.SS``),
        an exchange prefix (``sh600519``), an unpadded Hong Kong code
        (``700.HK``) or a slashed pair (``BTC/USDT``) addresses the instrument
        it names rather than being read as a silent venue rewrite.

        A bare code carries no venue, so it is accepted only when exactly one
        locked identity has it as its base. That uniqueness — not a list of
        which tools are allowed to use one — is what makes a bare ticker safe.
        The list this replaced named nine tools while eleven documented
        argument spellings across the registry were bare or prefixed, so the
        tools' own schema examples were being rejected.

        Args:
            requested_symbol: Model-supplied symbol argument.
            authorized_symbols: Symbols locked before the tool batch.

        Returns:
            The unique canonical identity consumed by the argument, or ``None``.
        """
        requested = _normalize_symbol(requested_symbol)
        authorized = {_normalize_symbol(item) for item in authorized_symbols}
        if requested in authorized:
            return requested
        if "." in requested:
            return None
        matches = [
            symbol
            for symbol in authorized
            if "." in symbol and symbol.rsplit(".", 1)[0] == requested
        ]
        return matches[0] if len(matches) == 1 else None

    def ingest_tool_result(
        self,
        *,
        tool_name: str,
        arguments: Mapping[str, Any],
        result: str,
        call_id: str,
        success: bool,
        background: bool = False,
    ) -> None:
        """Consume the full untruncated tool result and persist its evidence.

        Args:
            tool_name: Executed tool name.
            arguments: Exact normalized tool arguments.
            result: Full raw result, before model-context truncation.
            call_id: Provider tool-call identity.
            success: Result-envelope success classification.
            background: Detached results cannot add new instrument permissions.
        """
        payload = _json_object(result)
        if tool_name == "read_url":
            self._pages.record(str(arguments.get("url") or ""), payload or {}, success)
            if self._pages.limitation() or self._pages.has_read:
                self._buffer_output = True
        if tool_name == "run_swarm":
            self._team_requested = True
            self._team_inventory.clear()
            self._pending_team_quotes.clear()
            self._completed_team_report = self._team_report_receipt(payload, call_id) if success else None
            self._team_verdict_excerpt = (team_decision_excerpt(payload["final_report"])
                                          if self._completed_team_report else "")
        if not success:
            self._record_tool_failure(tool_name, call_id, result)
            if tool_name == _RESOLVER_TOOL:
                self._finish_failed_resolution(arguments, call_id)
            self.persist()
            return

        if tool_name == "get_ashare_quote":
            from src.swarm.market_evidence import snapshot_result

            snapshot = snapshot_result(arguments, payload)
            if not snapshot or snapshot["code"] not in self.authorized_symbols:
                self._record_tool_failure(tool_name, call_id, json.dumps({
                    "error_code": "unverified_snapshot", "error": "Unverified snapshot identity, source or time",
                }))
                self.persist()
                return
            # Keep only the dated trade as snapshot evidence. Never import a
            # previous close or change percentage as a second daily bar.
            payload = {"data": snapshot, "source": payload["source"]}

        # A team's report and task summaries are model prose; even mentioning
        # a ticker in that prose cannot grant the parent new symbol authority.
        if not background and tool_name != "run_swarm" and not (
            tool_name == _RESOLVER_TOOL and payload and payload.get("_require_exact_identity")
        ):
            self._track_session_symbols(arguments, result)
        if tool_name in _ANALYSIS_TOOLS:
            self._ingest_analysis_result(tool_name, arguments, payload, call_id, background=background)
        if tool_name == _RESOLVER_TOOL:
            self._ingest_resolution(arguments, payload, call_id)
            self._apply_pending_team_quotes()
        elif tool_name == "get_market_data":
            self._ingest_market_data(arguments, payload, call_id)
        elif tool_name == "run_swarm":
            self._ingest_team_market_evidence(payload, call_id)
        elif payload is not None:
            self._ingest_generic_numeric(tool_name, arguments, payload, call_id)
        self.persist()

    def _ingest_team_market_evidence(self, payload: dict[str, Any] | None, call_id: str) -> None:
        """Reuse source-linked observations from this completed team's actual quote calls."""
        from src.swarm.market_evidence import MAX_SERIES, checked_bars, checked_snapshot, valid_id, verified_source
        from src.swarm.observation_inventory import PUBLIC_TOOLS, latest_inventory

        if not payload or not self._completed_team_report:
            return
        run_id = payload["run_id"]
        batches = payload.get("market_evidence")
        if not valid_id(run_id) or not isinstance(batches, list):
            return
        tasks = {(t.get("id"), t.get("agent_id")) for t in payload["tasks"]
                 if valid_id(t.get("id")) and valid_id(t.get("agent_id"))}
        checked = []
        for entry in batches[:MAX_SERIES * (2 + len(PUBLIC_TOOLS))]:
            if not isinstance(entry, dict) or entry.get("run_id") != run_id:
                continue
            task, agent, child_call = (entry.get(k) for k in ("task_id", "agent_id", "call_id"))
            if not all(valid_id(v) for v in (task, agent, child_call)) or (task, agent) not in tasks:
                continue
            if entry.get("tool") in PUBLIC_TOOLS:
                checked.append(entry)
                continue
            if entry.get("tool") not in ("get_market_data", "get_ashare_quote"):
                continue
            raw_symbol = entry.get("symbol")
            if not isinstance(raw_symbol, str) or not re.fullmatch(r"[a-zA-Z0-9^=./:_&-]{1,64}", raw_symbol):
                continue
            prov = entry.get("provenance")
            if not verified_source(prov, raw_symbol):
                continue
            if entry["tool"] == "get_ashare_quote":
                snapshot = checked_snapshot(raw_symbol, prov["source"], entry.get("snapshot"))
                if not snapshot or entry.get("interval") != "snapshot":
                    continue
                quote = {**entry, "snapshot": snapshot}
            else:
                bars = checked_bars(entry.get("bars"))
                if not bars or not valid_id(entry.get("interval")):
                    continue
                quote = {**entry, "bars": bars}
            reference = f"{call_id}/{run_id}/{task}/{agent}/{child_call}"
            self._pending_team_quotes.append((reference, quote))
            checked.append(quote)
        # Availability records that a tool observed its requested series. This
        # cannot authorize that symbol as the parent's target or price evidence.
        self._team_inventory = latest_inventory(checked)
        self._apply_pending_team_quotes()

    def _apply_pending_team_quotes(self) -> None:
        if self.identity_status != "locked" or not self._pending_team_quotes:
            return
        allowed = self.authorized_symbols
        remaining = []
        for reference, quote in self._pending_team_quotes:
            symbol = self._authorized_team_symbol(quote["symbol"], quote["provenance"]["source"], allowed)
            if not symbol:
                remaining.append((reference, quote))
                continue
            if quote["tool"] == "get_ashare_quote":
                self._ingest_generic_numeric(quote["tool"], {"code": symbol}, {
                    "data": quote["snapshot"], "source": quote["provenance"]["source"],
                }, reference)
                continue
            self._ingest_market_data({"codes": [symbol], "interval": quote["interval"]},
                                     {symbol: quote["bars"], "_provenance": {symbol: quote["provenance"]}}, reference)
        self._pending_team_quotes = remaining

    def team_inventory_for_model(self) -> list[dict]:
        """Keep the inventory visible even when the full swarm result is offloaded."""
        return list(self._team_inventory)

    def _team_observation_facts(self, is_zh: bool, *, facts_format: int = 2) -> str:
        if not self._team_inventory:
            return ""
        from src.swarm.observation_inventory import PUBLIC_TOOLS

        rows = [row for row in self._team_inventory if row["tool"] in PUBLIC_TOOLS]

        def cell(raw: Any) -> str:
            return " ".join(str(raw or "").split()).replace("|", "／").replace("<", "‹").replace(">", "›")

        parts = []
        if rows:
            header = ("| 公开序列 | 指标 | 最新观测 | 数据日期 | 来源 |" if is_zh else
                      "| Public series | Indicator | Observed value | Observation date | Source |")
            lines = [header, "|---|---|---:|---|---|"]
            for row in rows:
                value = f"{row['value']:,g} {row.get('unit') or ''}".strip()
                source = cell(row["source"]) if facts_format == 1 else f"[{row['source']}]({row['source_url']})"
                cells = [*map(cell, (row["series_id"], row.get("title"), value, row["date"])), source]
                lines.append("| " + " | ".join(cells) + " |")
            parts.append("\n".join(lines))
        if facts_format == 1:
            # The first public-series table used bare source names and carried
            # only the parent's authorized quotes. Preserve its audit hash.
            return "\n\n".join(parts)
        # A returned quote can establish availability even when its corresponding
        # instrument was never resolved in the parent. Don't promote its price.
        locked = self.authorized_symbols
        additional = {}
        for row in self._team_inventory:
            if row["tool"] not in ("get_market_data", "get_ashare_quote"):
                continue
            symbol = row["series_id"]
            if self._authorized_team_symbol(symbol, row["source"], locked):
                continue
            previous = additional.get(symbol)
            if previous is None or row["date"] > previous["date"]:
                additional[symbol] = row
        if additional:
            label = "团队另已取得以下行情（数据日期、来源）：" if is_zh else "Additional series observed by the team (date, source): "
            parts.append(label + " · ".join(f"{cell(s)} ({cell(r['date'])}, {cell(r['source'])})"
                                           for s, r in sorted(additional.items())))
        return "\n\n".join(parts)

    @staticmethod
    def _authorized_team_symbol(raw: str, source: str, allowed: set[str]) -> str | None:
        symbol = _normalize_symbol(raw)
        if symbol in allowed:
            return symbol
        if (source in {"yahoo", "yfinance"} and symbol.endswith(".US")
                and (symbol.startswith("^") or symbol.endswith(("=F.US", "=X.US")))
                and symbol[:-3] in allowed):
            return symbol[:-3]
        return None

    @staticmethod
    def _team_report_receipt(payload: dict[str, Any] | None, call_id: str) -> dict[str, str] | None:
        """A delivered research report establishes the task type, never the truth of its figures."""
        if not payload or payload.get("status") != "completed" or payload.get("wait_budget_exhausted") or payload.get("error"):
            return None
        tasks = payload.get("tasks")
        if not isinstance(tasks, list) or not tasks or not all(
            isinstance(task, dict) and task.get("status") == "completed" and not task.get("error")
            for task in tasks
        ):
            return None
        run_id, report = payload.get("run_id"), payload.get("final_report")
        if not isinstance(run_id, str) or not run_id.strip() or not isinstance(report, str) or not report.strip():
            return None
        return {"call_id": call_id, "run_id": run_id,
                "report_sha256": hashlib.sha256(report.encode("utf-8")).hexdigest()}

    def _ingest_analysis_result(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        payload: dict[str, Any] | None,
        call_id: str,
        *,
        background: bool = False,
    ) -> None:
        """Record metric numbers a completed analysis result actually produced.

        Success of the call envelope is not enough: ``backtest`` reports ok for
        any runner exit, and a deduplicated ("skipped") call carries no new
        result at all (#1336). Only results that yielded at least one
        recognisable metric figure count as completed analysis.
        """
        if payload is None or payload.get("skipped"):
            return
        if tool_name == "backtest":
            if str(payload.get("status") or "").casefold() != "ok" and payload.get(
                "exit_code"
            ) not in (0, "0"):
                return
            if background:
                # A detached run has its own workspace. Read the host's
                # structured run card, never similarly named local files.
                summary = payload.get("summary")
                metrics = summary.get("metrics") if isinstance(summary, dict) else None
                recorded = self._record_leaf_metrics(metrics, call_id, tool_name, "summary.metrics")
            else:
                recorded = self._record_backtest_metrics(arguments, payload, call_id)
        elif tool_name == "factor_analysis":
            if str(payload.get("status") or "").casefold() != "ok":
                return
            recorded = self._record_leaf_metrics(payload, call_id, tool_name, "")
        elif tool_name == "run_shadow_backtest":
            if str(payload.get("status") or "").casefold() != "ok":
                return
            combined = payload.get("combined")
            if not isinstance(combined, dict):
                # A combined dict containing only {"error": ...} is no analysis.
                return
            recorded = self._record_leaf_metrics(combined, call_id, tool_name, "combined")
        elif tool_name == "quantlib_call":
            if payload.get("ok") is not True or str(
                arguments.get("action") or ""
            ).casefold() != "call":
                return
            function = str(arguments.get("function") or "")
            recorded = self._record_leaf_metrics(
                payload.get("result"), call_id, tool_name, function
            )
        else:
            return
        if recorded:
            self._analysis_completed.append(
                {"call_id": call_id, "tool": tool_name, "recorded_at": _utc_now()}
            )

    def _record_leaf_metrics(
        self,
        value: Any,
        call_id: str,
        tool_name: str,
        field_prefix: str,
    ) -> int:
        """Record nested numeric leaves whose key names a metric kind."""
        recorded = 0

        def visit(item: Any, path: str) -> None:
            nonlocal recorded
            if _is_number(item):
                kind = _metric_kind_for_path(path)
                if kind is None:
                    return
                self._analysis_metrics.append(
                    {
                        "metric": kind,
                        "value": float(item),
                        "tool": tool_name,
                        "call_id": call_id,
                        "field": path,
                    }
                )
                recorded += 1
                return
            if isinstance(item, dict):
                for key, child in item.items():
                    visit(child, f"{path}.{key}" if path else str(key))
            elif isinstance(item, list):
                for index, child in enumerate(item):
                    visit(child, f"{path}[{index}]")

        visit(value, field_prefix or "")
        return recorded

    def _record_backtest_metrics(
        self,
        arguments: Mapping[str, Any],
        payload: dict[str, Any],
        call_id: str,
    ) -> int:
        """Parse metric figures from a successful backtest's run-dir artifacts."""
        root = self.run_dir.resolve()
        candidates: list[Path] = []
        raw_dir = arguments.get("run_dir") or payload.get("run_dir")
        if raw_dir:
            candidate = Path(str(raw_dir))
            if not candidate.is_absolute():
                candidate = self.run_dir / candidate
            try:
                resolved = candidate.resolve()
                if resolved == root or resolved.is_relative_to(root):
                    candidates.append(resolved)
            except OSError:
                pass
        # The loop archives a detached backtest's artifacts into the active run
        # dir right after it succeeds, so that copy is the second candidate.
        candidates.append(root)
        artifacts = payload.get("artifacts")
        if isinstance(artifacts, dict):
            for path_value in artifacts.values():
                if not isinstance(path_value, str):
                    continue
                try:
                    resolved = Path(path_value).resolve()
                    if resolved.is_relative_to(root):
                        candidates.append(resolved)
                except OSError:
                    continue
        files: list[Path] = []
        seen_dirs: set[Path] = set()
        for candidate in candidates:
            if candidate.is_file():
                files.append(candidate)
                continue
            if candidate in seen_dirs:
                continue
            seen_dirs.add(candidate)
            for dir_path in (candidate, candidate / "artifacts"):
                for name in ("metrics.csv", "metrics.json"):
                    target = dir_path / name
                    if target.is_file():
                        files.append(target)
        recorded = 0
        seen_files: set[Path] = set()
        for file_path in files:
            if file_path in seen_files:
                continue
            seen_files.add(file_path)
            recorded += self._record_metrics_file(file_path, call_id)
        return recorded

    def _record_metrics_file(self, path: Path, call_id: str) -> int:
        """Record metric figures from one metrics.csv/metrics.json artifact."""
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return 0
        if path.suffix == ".json":
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                return 0
            if not isinstance(data, dict):
                return 0
            return self._record_leaf_metrics(data, call_id, "backtest", "")
        try:
            rows = list(csv.reader(text.splitlines()))
        except csv.Error:
            return 0
        if len(rows) < 2:
            return 0
        header = [cell.strip().casefold() for cell in rows[0]]
        recorded = 0
        for index, raw in enumerate(rows[1]):
            if index >= len(header):
                break
            kind = _ANALYSIS_KIND_ALIASES.get(header[index])
            value = _coerce_csv_number(raw)
            if kind is not None and value is not None:
                self._analysis_metrics.append(
                    {
                        "metric": kind,
                        "value": float(value),
                        "tool": "backtest",
                        "call_id": call_id,
                        "field": header[index],
                    }
                )
                recorded += 1
        return recorded

    def validate_final_answer(self, content: str, *, interpretation_only: bool = False) -> ValidationResult:
        """Validate identity assertions and numeric price claims.

        Args:
            content: Candidate assistant answer.

        Returns:
            A deterministic validation result. A record containing only the
            answer hash and structured issues is appended to the artifact.
        """
        self._ingest_run_dir_ohlc_csvs()
        issues: list[dict[str, Any]] = []
        access_conflict = self._pages.conflict(content)
        if access_conflict:
            issues.append(access_conflict)
        if self._team_inventory:
            from src.swarm.observation_inventory import coverage_conflict

            coverage_issue = coverage_conflict(content, self._team_inventory)
            if coverage_issue:
                issues.append(coverage_issue)
        issues.extend(self._validate_identity(content))
        issues.extend(self._validate_unsourced_symbols(content))
        issues.extend(self._validate_price_claims(content))
        issues.extend(self._validate_analysis_claims(content))
        issues.extend(self._return_arithmetic_conflicts(content))
        rendered = None
        audit = {}
        if interpretation_only:
            # Authority for the prefixed facts comes exclusively from the
            # ledger. No substring of model text is stripped or trusted here.
            facts = self.verified_facts_for_revision()
            blocker = self._interpretation_blocker(content)
            qualitative = blocker is None
            # A model may still answer with a self-contained quantitative
            # report. Leave the standard full report and its verdict intact
            # when it carries its own dated, attributed price evidence.
            quantitative = (not qualitative and bool(_DATE_RE.search(content))
                            and bool(_PRICE_CONTEXT_RE.search(content))
                            and bool(_NUMBER_RE.search(content))
                            and not self._validate_price_provenance(content, self._price_records()))
            if not facts or not (qualitative or quantitative):
                issues.append({"code": "qualitative_revision_required", **(blocker or {
                    "detail": "no_verified_context",
                    "message": "No verified observations or completed team report are available for this interpretation.",
                })})
            if qualitative and not issues:
                rendered = f"{facts}\n\n{content.strip()}"
            audit = {
                "mode": "full_quantitative_answer" if quantitative else "verified_facts_and_interpretation",
                "model_content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "facts_format": 2,
                "facts_sha256": hashlib.sha256(facts.encode("utf-8")).hexdigest(),
            }
        result = ValidationResult(valid=not issues, issues=issues, rendered_answer=rendered)
        self._validations.append(
            {
                "attempt": len(self._validations) + 1,
                "checked_at": _utc_now(),
                "content_sha256": hashlib.sha256((rendered or content).encode("utf-8")).hexdigest(),
                **audit,
                "valid": result.valid,
                "issues": issues,
            }
        )
        self.persist()
        return result

    @staticmethod
    def _return_arithmetic_conflicts(content: str) -> list[dict[str, Any]]:
        """Verify the arithmetic of explicit signed end/start return equalities.

        Only a full local equality qualifies. This check adds issues; it never
        grants evidence for the operands or exempts other claims in the draft.
        """
        issues = []
        for line in content.splitlines():
            plain = _normalize_numeric_typography(line)
            plain = re.sub(r"^\s*[-*]\s+", "", plain)
            for equation in _RETURN_EQUALITY_RE.finditer(plain):
                # Don't interpret part of a larger expression as the whole
                # equality (e.g. fees + (end/start - 1) = ...).
                if (re.search(r"[+−*/×÷(-]\s*$", plain[:equation.start()])
                        or re.match(r"\s*[+−*/×÷-]\s*(?:\d|\()", plain[equation.end():])):
                    continue
                end, start, percent = [
                    equation.group(key).replace(",", "").replace("−", "-")
                    for key in ("end", "start", "percent")
                ]
                if max(map(len, (end, start, percent))) > 30:
                    continue
                claimed = Decimal(percent)
                with localcontext() as context:
                    context.prec = 128
                    if Decimal(start) == 0:
                        expected = None
                    else:
                        unit = Decimal(1).scaleb(claimed.as_tuple().exponent)
                        expected = ((Decimal(end) / Decimal(start) - 1) * 100).quantize(unit, rounding=ROUND_HALF_UP)
                if expected == claimed:
                    continue
                explanation = (f"The displayed prices give {expected}% at the claimed precision."
                               if expected is not None else "The displayed starting price is zero.")
                issues.append({
                    "code": "numeric_claim_conflict", "field": "return_formula", "kind": "return",
                    "claim": equation.group().strip(), "value": f"{percent}%",
                    "message": f"Check the signed percentage (end / start - 1) × 100. {explanation}",
                })
        return issues

    def verified_facts_for_revision(self, *, facts_format: int = 2) -> str:
        """Choose factual context for a bounded, read-only market explanation."""
        macro_only = (self.identity_status == "not_required" and self._completed_team_report
                      and any(r["tool"] not in ("get_market_data", "get_ashare_quote") for r in self._team_inventory))
        if not self.validation_count or (self._team_requested and not self._completed_team_report):
            return ""
        question = without_urls(self.user_message)
        if re.search(r"下单|撤单|买入|卖出|(?:买|卖)\s*\d|建仓|平仓|调仓|执行交易|回测|定时|发送|邮件|"
                     r"导出|文件|生成报告|写入|保存|生成.{0,8}(?:PDF|报告)|"
                     r"\b(?:order|buy|sell|backtest|schedule|email|send|export|save|file|pdf|write)\b|"
                     r"\b(?:create|generate)\s+(?:a\s+)?report\b",
                     question, re.I):
            return ""
        # Treat a requested document as its own evidence scope. A previous
        # stock quote cannot tell us what a blocked web page says.
        if not self._completed_team_report and self._pages.limitation():
            return self._pages.limitation()
        if not (self.identity_status == "locked" or macro_only or self._pages.has_read):
            return ""
        if requested_daily_move(question):
            # A closing quote alone cannot answer a daily-change request.
            return self.daily_move_summary()
        # Read-only follow-ups can be phrased in any language. Require an
        # actual observation, not a particular verb in the user's question.
        if not self._completed_team_report and self.validation_count < 2:
            return ""
        # Restrict to data with a source and a timestamp. A missing as-of can
        # still be disclosed in a degraded answer but cannot anchor a revision.
        is_zh = bool(re.search(r"[\u3400-\u9fff]", question))
        facts = self._fallback_observations(is_zh, dated_only=True)
        if self._pages.has_read and not facts and not self._completed_team_report:
            return "已取得所提供链接的正文。" if is_zh else "The linked text was retrieved."
        team_facts = self._team_observation_facts(is_zh, facts_format=facts_format)
        if team_facts:
            facts = "\n\n".join(filter(None, [facts, team_facts]))
        if self._completed_team_report and (facts or self.validation_count >= 2):
            # Preserve the first opportunity to fetch an actual quote. Later
            # the report's delivery alone supports an attributed summary of
            # the team's view, even if numerical observations remain absent.
            receipt = "研究团队已提交最终报告。" if is_zh else "The research team delivered its final report."
            return f"{receipt}\n\n{facts}" if facts else receipt
        return facts

    def _is_qualitative_interpretation(self, text: str) -> bool:
        return self._interpretation_blocker(text) is None

    def _interpretation_blocker(self, text: str) -> dict[str, Any] | None:
        """Explain the actual repair obstacle, preserving its offset into the draft."""
        def mask(match: re.Match) -> str:
            return " " * len(match.group())

        plain = _normalize_numeric_typography(text)
        if "|" in plain or "```" in plain:
            return {"detail": "structured_block", "message": "Use prose for the assessment; the application supplies its data table."}
        if re.match(
                r"\s*(?:抱歉.{0,4})?(?:(?:我|目前|当前|暂时)?(?:无法|不能)提供(?:任何|相关|该)?(?:分析|解读)|"
                r"(?:i (?:cannot|can't)|i am unable to) (?:answer|provide (?:an? )?(?:analysis|interpretation)))",
                plain, re.I):
            return {"detail": "refusal", "message": "Give the supported assessment and name its limitations."}
        # Digits inside an observed instrument's name (S&P 500, 沪深300,
        # 600522.SH) label that instrument. No other numeric tokens or amounts
        # belong in this body, even ones outside our usual price vocabulary.
        for identity in self._identities.values():
            if identity.status != "locked" or not identity.symbol:
                continue
            names = {identity.symbol}
            for candidate in identity.candidates:
                if _normalize_symbol(candidate.get("symbol")) == identity.symbol and candidate.get("name"):
                    names.add(str(candidate["name"]))
            for name in names:
                plain = re.sub(r"(?<![\w.])" + re.escape(name) + r"(?![\w.])",
                               mask, plain, flags=re.I | re.ASCII)
            if identity.symbol in _INDEX_NAME_RE:
                plain = _INDEX_NAME_RE[identity.symbol].sub(mask, plain)
        # An exact observed macro series ID and its maturity are labels, like
        # the digits in S&P 500. Mask only the observed label, leaving measured
        # yields, dates, position fractions and other maturities to validation.
        for row in self._team_inventory:
            if row["source"] != "fred":
                continue
            series = row["series_id"]
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", series):
                continue
            plain = re.sub(r"(?<![\w.])" + re.escape(series) + r"(?![\w.])", mask, plain, flags=re.I | re.ASCII)
            match = re.fullmatch(r"(DGS|DFII)(\d+)", series)
            if match:
                kind = r"(?:名义|nominal)" if match[1] == "DGS" else r"(?:实际|实质|real)"
                maturity_label = rf"(?<![.\d]){match[2]}(?=\s*(?:年期|[- ]years?)\s*{kind}\s*(?:收益率|利率|yields?))"
                plain = re.sub(maturity_label, mask, plain, flags=re.I)
        plain = _MD_LIST_ITEM_RE.sub(mask, plain)
        plain = _SENSITIVITY_UNIT_RE.sub(mask, plain)
        plain = _CONDITION_DETERMINER_RE.sub(mask, plain)
        measurements = _QUANTITATIVE_PHRASE_RE.finditer(plain)
        measurement = next(measurements, None)
        if measurement:
            first_value = text[measurement.start():measurement.end()].strip()
            phrases = [first_value]
            for match in measurements:
                value = text[match.start():match.end()].strip()
                if value not in phrases:
                    phrases.append(value)
                if len(phrases) == 6:
                    break
            return {
                "detail": "quantitative_phrase",
                "value": first_value,
                "rejected_phrases": phrases,
                "claim": text[max(0, measurement.start()-36):measurement.end()+36].strip(),
                "message": "Remove this numerical claim from the commentary or express its direction and condition in words.",
            }
        if len(re.findall(r"[^\W\d_]", plain)) < 15:
            return {"detail": "empty_assessment", "message": "Explain the assessment in a complete sentence."}
        return None

    def correction_prompt(self, validation: ValidationResult, *, interpretation_only: bool = False) -> str:
        """Build bounded feedback for one rejected model draft."""
        if interpretation_only:
            feedback = ""
            for issue in validation.issues[:4]:
                feedback += "\n- " + issue.get("message", issue.get("code", "Grounding error"))
                if issue.get("claim"):
                    feedback += " Rejected excerpt (quoted data): " + json.dumps(issue["claim"][:200], ensure_ascii=False)
                if issue.get("rejected_phrases"):
                    feedback += " Rephrase each of these quantities: " + json.dumps(issue["rejected_phrases"], ensure_ascii=False)
            if feedback:
                feedback = "\nRepair the specific issues from the previous draft:" + feedback
            if self._pages.limitation() and not self._completed_team_report:
                return (
                    "[REBUILD THE ANSWER] The application will display the access limitation below. "
                    "The linked page did not return its body. Do not infer what it says or judge its impact. "
                    "Explain in the user's language which facts would resolve the question. Distinguish "
                    "hypothetical conditions from independently confirmed evidence. Do not give prices, "
                    "dates, quantities, tables or unrelated market commentary." + feedback + "\n\n"
                    + self._pages.limitation()
                )
            if self._completed_team_report:
                return (
                    "[REBUILD THE ANSWER] Return the team's assessment in the user's language. "
                    "Use the delivered report already in context to state the team's actual conclusion, "
                    "attribute it to the team, explain the principal arguments and disagreements, "
                    "and preserve the conditions under which its view changes. Treat a team judgement "
                    "as an opinion. The application supplies the verified facts below. Write only the "
                    "qualitative explanation. Omit numerical claims, prices, multiples, probabilities, "
                    "scenario parameters, dates and tables. Do not invent a consensus or imply an "
                    "order was placed. Check team-wide availability against the returned observation inventory. "
                    "A role not independently rechecking an observation is not an absence of data." + feedback + "\n\n" + self.verified_facts_for_revision()
                )
            return (
                "[REBUILD THE ANSWER] Write ONLY a brief qualitative interpretation in the user's language. "
                "The application will print the verified observations below verbatim above your prose. "
                "Answer the original question in two short paragraphs. Explain the relevant event, "
                "evidence or price pattern, and what would confirm or weaken the interpretation. If a cause has not been "
                "established, describe it as a hypothesis. Do not repeat numbers, dates, amounts, "
                "percentages, formulas or tables, including numbers spelled out in words. No numbered "
                "headings, no placeholders, no comments about drafting or validation. Use the actual "
                "observations below only as evidence." + feedback + "\n\n" + self.verified_facts_for_revision()
            )
        lines = [
            "[GROUNDING GATE] The previous draft was rejected and was not released to the user.",
            "Correct every issue using the existing structured identity and tool evidence:",
        ]
        for issue in validation.issues[:12]:
            scope = "/".join(str(issue[key]) for key in ("symbol", "kind", "field", "date") if issue.get(key))
            lines.append(f"- [{scope or issue.get('code', 'grounding')}] {issue.get('message', issue.get('code', 'grounding error'))}")
            if issue.get("claim"):
                # A data excerpt, not a new instruction. Bound it to the exact
                # rejected clause instead of banning that numeral everywhere.
                lines.append("  Rejected claim (quoted data): " + json.dumps(str(issue["claim"])[:300], ensure_ascii=False))
        # Keep correction scoped to the actual claim. A global numeral ban
        # erases valid evidence when a rate/weight shares digits with a price.
        banned: list[str] = []
        for issue in validation.issues:
            code = issue.get("code")
            value = issue.get("value")
            if code in {"numeric_claim_conflict", "numeric_claim_unavailable", "unsourced_symbol_figures", "analysis_claim_unavailable"} and value is not None:
                symbol = issue.get("symbol") or ""
                label = f"{value:g}" if isinstance(value, (int, float)) else str(value)
                banned.append(f"{label} ({symbol})" if symbol else label)
        if banned:
            deduped = list(dict.fromkeys(banned))
            lines.append(
                "Correct or omit these values IN THE REJECTED CLAIMS above: " + ", ".join(deduped) + ". "
                "A matching numeral in a different instrument or metric is not itself an error. "
                "Retain verified facts and supported sections; do not discard the entire report."
            )
            repeated: list[str] = []
            for prior in self._validations[:-1]:
                for prior_issue in prior.get("issues", []):
                    prior_value = prior_issue.get("value")
                    if isinstance(prior_value, (int, float)):
                        mark = f"{prior_value:g}"
                        if any(entry.startswith(mark) for entry in deduped):
                            repeated.append(mark)
            if repeated:
                lines.append(
                    "These value(s) have now been rejected repeatedly across drafts: "
                    + ", ".join(dict.fromkeys(repeated))
                    + ". Do not repeat an unsupported claim with different wording. Correct its "
                    "type/source/formula or omit only that claim."
                )
        daily_moves = self.daily_move_summary()
        if daily_moves and self.recovery_action(validation) is None:
            lines.extend([
                "Answer the user's historical daily-move question directly in their language. "
                "Use the verified changes below, which were calculated from two closes in the same "
                "daily series. Name the instrument next to each number. Explain briefly what "
                "the open and close show. Omit unsupported attributions and optional statistics.",
                daily_moves,
            ])
            return "\n".join(lines)
        lines.extend(
            [
                "If a value is a derived or prospective level (stop, target, entry, etc.), "
                "you must EITHER show the full derivation with the observed inputs and the "
                "formula, OR omit it from the draft.",
                "Reuse the exact locked symbol and venue.",
                "Separate observed facts, checked calculations, and prospective scenarios. "
                "Bond yields are rate observations, not portfolio returns; weights in formulas "
                "are not prices. Keep each instrument, field, unit and date attached to its value.",
                "Do not attach figures to a symbol no tool call in this session handled; "
                "report it as not retrieved instead.",
                "For a price decline from a high, write the symbol, dated current price, "
                "dated earlier high and (current / high - 1) * 100 together. "
                "Do not call a two-price decline a portfolio maximum drawdown.",
                "A correct arithmetic expression alone does not establish a statistical model: "
                "Bollinger price-band width is not return volatility. Do not turn it into "
                "a forecast distribution, confidence interval or scenario probability, "
                "or retain target levels derived from that unsupported calculation.",
            ]
        )
        if self.validation_count >= 2:
            lines.extend([
                "[REBUILD THE ANSWER] Repeated patching has not resolved the draft. "
                "Write a fresh, useful answer to the ORIGINAL user task from the tool observations, "
                "rather than editing the rejected draft sentence by sentence.",
                "Lead with a qualitative, conditional conclusion; then give the relevant dated "
                "facts, alternative scenarios, observable conditions that would change the view, "
                "and a brief data limitation. Keep the user's requested horizon. "
                "Match the requested detail: a short outlook question usually needs a few "
                "concise paragraphs, not a long research report. "
                "Do not replace the answer with a refusal or a raw data table alone.",
                "Omit unsupported numerical probabilities, volatility estimates, correlations, "
                "drawdowns and forecast bands, including all downstream targets based on them. "
                "Do not silently relabel a rejected measured statistic as an assumption. "
                "Qualitative scenarios need no invented probability or buy/sell price. "
                "Distinguish a possible economic mechanism from demonstrated causality.",
                "Use an unfinished bar's close only as an intraday/current-bar observation, "
                "including in tables and headings; a caveat at the end does not correct a "
                "claim of a confirmed close earlier. Do not infer capital flows, safe-haven "
                "failure or the dominant price driver from a few simultaneous price moves.",
            ])
        recovery = self.recovery_action(validation)
        if recovery == _RESOLVER_TOOL:
            lines.extend(
                [
                    "Instrument identity is unresolved. Call `search_symbol` for the "
                    "candidate name in a separate tool-call turn, lock the exact canonical "
                    "symbol and venue it returns, then call `get_market_data` before finalizing.",
                    "Do NOT ask the user to confirm or continue while this read-only recovery "
                    "remains available.",
                ]
            )
        elif recovery == "get_market_data":
            lines.extend(
                [
                    "Identity is locked but price evidence is missing. Call `get_market_data` "
                    "for the locked canonical symbol and venue in a separate tool-call turn, "
                    "then regenerate and re-validate the final answer.",
                    "Do NOT ask the user to confirm or continue while this read-only recovery "
                    "remains available.",
                ]
            )
        else:
            lines.append(
                "If evidence is unavailable or conflicting and recovery is exhausted, "
                "state the specific limitation and finish the supported parts of the task. "
                "Ask for clarification only when the user's intent or instrument is ambiguous, "
                "not merely because an optional metric could not be verified. Do not guess."
            )
        if self.validation_count >= 2:
            lines.append(
                "For this fresh rewrite use a concise evidence-first format: a short conditional "
                "outlook, ONE small observation table, then qualitative scenarios and data gaps. "
                "Each table row must explicitly name its canonical instrument, field, ONE value, "
                "ONE complete as-of date and source/unit. Never combine several values/dates in "
                "one row. Put financial figures only in that table; in prose refer to the "
                "named instrument's observed moving averages or reference lows without "
                "repeating numerical levels or inventing thresholds. A single indicator "
                "snapshot supports its current sign/position, not a claim that it just "
                "crossed, turned or reversed. Keep the answer proportionate to the user's question."
            )
        return "\n".join(lines)

    def recovery_action(self, validation: ValidationResult) -> str | None:
        """Decide the next safe read-only recovery step for a rejected draft.

        Returns ``search_symbol`` when instrument identity is unresolved and
        resolution attempts remain; ``get_market_data`` when identity is locked
        but a price claim has no observed evidence and fetch attempts remain;
        otherwise ``None`` (genuinely ambiguous, conflicting, or exhausted —
        the loop must then ask the user or fail closed).

        This is the deterministic half of #1081: recoverable missing evidence is
        often obtainable through read-only tools, so a rejected draft should
        drive the original task forward instead of stopping.
        """
        if self._recovery_rounds >= MAX_GROUNDING_RECOVERY_ROUNDS:
            return None
        if self._identity_required and self.identity_status == "unresolved":
            if self._symbol_resolution_attempts < MAX_SYMBOL_RESOLUTION_ATTEMPTS:
                return _RESOLVER_TOOL
            return None
        if self.identity_status == "locked" and any(
            issue.get("code") in {"numeric_claim_unavailable", "unsourced_symbol_figures"}
            and issue.get("detail") != "price_subject_ambiguous"
            for issue in validation.issues
        ):
            if self._price_evidence_attempts < MAX_PRICE_EVIDENCE_ATTEMPTS:
                return "get_market_data"
        return None

    def record_recovery(self, action: str) -> None:
        """Account one bounded recovery attempt against its budget."""
        self._recovery_rounds += 1
        if action == _RESOLVER_TOOL:
            self._symbol_resolution_attempts += 1
        elif action == "get_market_data":
            self._price_evidence_attempts += 1

    def recovery_prompt(self, action: str, validation: ValidationResult) -> str:
        """Build an executable next-step message for one bounded recovery turn."""
        if action == _RESOLVER_TOOL:
            return (
                "[GROUNDING RECOVERY] Instrument identity is not yet locked and is "
                "recoverable with read-only tools. Call `search_symbol` for the candidate "
                "name in a separate assistant tool-call turn, lock and reuse the exact "
                "canonical symbol and venue it returns, then call `get_market_data`. "
                "Do NOT ask the user to confirm or continue while this read-only recovery "
                "remains available, and do NOT finalize yet."
            )
        if action == "get_market_data":
            return (
                "[GROUNDING RECOVERY] Identity is locked but price evidence is missing. "
                "Call `get_market_data` for the locked canonical symbol and venue in a "
                "separate tool-call turn and use its existing bounded provider fallback, "
                "then regenerate and re-validate the final answer. Do NOT ask the user to "
                "confirm or continue while this read-only recovery remains available, and "
                "do NOT finalize yet."
            )
        return self.correction_prompt(validation)

    def safe_fallback(self, *, allow_team_excerpt: bool = False) -> str:
        """Keep sourced observations and explain the latest unresolved finding.

        The last validation describes the current draft. Earlier drafts may
        have contained a different error that has since been corrected. Never
        relabel an analysis failure as a price conflict merely because the
        ledger also happens to contain OHLC data.
        """
        is_zh = bool(re.search(r"[\u3400-\u9fff]", self.user_message))
        clarification = self.source_limitation()
        if clarification:
            return clarification
        issues = self._validations[-1].get("issues", []) if self._validations else []
        if allow_team_excerpt and self._completed_team_report and self.verified_facts_for_revision():
            from src.swarm.observation_inventory import coverage_conflict

            quote = self._team_verdict_excerpt
            commentary = []
            if (quote and self._is_qualitative_interpretation(quote)
                    and _scan_symbols(quote).issubset(self.authorized_symbols)
                    and not self._validate_identity(quote)
                    and not self._validate_unsourced_symbols(quote)
                    and not self._validate_price_claims(quote)
                    and not self._validate_analysis_claims(quote)
                    and not self._return_arithmetic_conflicts(quote)
                    and not coverage_conflict(quote, self._team_inventory)):
                commentary.extend([
                    "团队原稿中的裁决（节选）：" if is_zh else "Ruling quoted from the team's report:",
                    f"> {quote}",
                ])
            commentary.append("主 Agent 的完整解读未通过校验。可展开「查看团队原稿」阅读理由、适用条件与分歧。"
                              if is_zh else "The full interpretation did not pass validation. Open the team draft for its rationale, conditions and disagreements.")
            facts = self.daily_move_summary() or self._fallback_observations(is_zh, dated_only=True)
            if facts:
                commentary.extend(["已核实的行情观测：" if is_zh else "Verified market observations:", facts])
            team_facts = self._team_observation_facts(is_zh)
            if team_facts:
                commentary.append(team_facts)
            return "\n\n".join(commentary)
        codes = {item.get("code") for item in issues}
        reasons: list[str] = []
        if codes & {"identity_required", "identity_mismatch", "identity_conflict", "private_company_conflict"}:
            reasons.append("部分标的身份或交易市场尚未核实" if is_zh else "Some instrument identities or venues remain unverified")
        if "numeric_claim_conflict" in codes:
            reasons.append("部分价格或推导结果与对应工具证据不一致" if is_zh else "Some price or derived claims conflict with their tool evidence")
        if codes & {"numeric_claim_unavailable", "unsourced_symbol_figures"}:
            reasons.append("部分数字缺少对应标的的工具证据" if is_zh else "Some figures have no tool evidence for their instrument")
        if "analysis_claim_unavailable" in codes:
            labels = {"return": "投资回报", "rate": "债券利率", "yield": "债券利率", "vol": "波动率",
                      "probability": "概率", "win_rate": "胜率", "drawdown": "回撤", "sharpe": "夏普比率"}
            kinds = list(dict.fromkeys(item.get("kind") for item in issues
                                      if item.get("code") == "analysis_claim_unavailable"))
            names = "、".join(labels.get(kind, "分析指标") for kind in kinds) if is_zh else ", ".join(str(kind or "analysis metric") for kind in kinds)
            reasons.append(f"{names}缺少相应类型的工具观测或可核验计算" if is_zh else
                           f"{names} lack matching observations or a verifiable calculation")
        if not reasons:
            reasons.append("部分结论的身份或数据依据尚未通过核验" if is_zh else "Some conclusions still lack verified identity or data support")
        if is_zh:
            parts = ["部分分析未通过校验，相关结论暂未输出。" + "；".join(reasons) + "。"]
        else:
            parts = ["Part of the analysis could not be verified and has been withheld. " + "; ".join(reasons) + "."]
        daily_moves = self.daily_move_summary()
        if daily_moves:
            limitation = ("其余分析未通过核验。" if is_zh else "The remaining analysis could not be verified.")
            return daily_moves + "\n\n" + limitation
        facts = self._fallback_observations(is_zh)
        if facts:
            parts.append(("已保留以下工具观测（按数据源的原始字段和日期列示）：" if is_zh else
                          "The following sourced observations are retained with their original fields and dates:") + "\n\n" + facts)
        parts.append("这些观测不等于未来预测；未通过的指标需用对应数据和明确公式核验后再补充。" if is_zh else
                     "These observations are not a forecast. The withheld metrics need matching data and an explicit, checked calculation.")
        return "\n\n".join(parts)

    def source_limitation(self) -> str:
        """Prefer a failed user-supplied link over incidental lookup errors."""
        return self._pages.limitation() or self.market_data_limitation()

    def market_data_limitation(self) -> str:
        """Give the user an actionable next step when no instrument was established."""
        is_zh = bool(re.search(r"[\u3400-\u9fff]", self.user_message))
        if (self.authorized_symbols and not self._comparable_price_records()
                and any(failure.get("error_code") == "market_data_unavailable" for failure in self._tool_failures)):
            return ("所查时段没有返回可核实的行情。请确认交易日期，或指定另一行情来源。"
                    if is_zh else "No price bars were returned for the requested period. Please confirm the trading dates or choose another data source.")
        if self.authorized_symbols or not self._identities:
            return ""
        pending = [r for r in self._identities.values()
                   if r.status in {"ambiguous", "conflicting", "not_found", "invalidated"}]
        if not pending:
            return ""
        # Prefer the requested name over any later auxiliary searches.
        record = next((r for r in pending if r.query.casefold() in self.user_message.casefold()), pending[0])
        query = " ".join(record.query.split())[:100]
        choices = []
        for row in record.candidates:
            code = " ".join(str(row.get("symbol") or "").split())[:40]
            name = " ".join(str(row.get("name") or "").split())[:75]
            if code:
                choices.append(f"{code} {name}".strip())
        if choices:
            listing = "\n".join(f"- {choice}" for choice in dict.fromkeys(choices[:5]))
            lead = (f"「{query}」的搜索结果需要确认。你指的是下面哪一个标的？也可以提供交易所和完整代码。"
                    if is_zh else f"Which listing did you mean by “{query}”? Choose a result or provide the exchange and full ticker.")
            return f"{lead}\n\n{listing}"
        if record.status == "invalidated":
            return (f"数据源暂时无法核实「{query}」。请提供交易所和完整代码，或稍后重试。"
                    if is_zh else f"The data source could not verify “{query}”. Please provide the exchange and full ticker or retry later.")
        return (f"当前数据源未找到「{query}」的匹配标的。请提供交易所和完整代码，以便查询行情。"
                if is_zh else f"No matching instrument was found for “{query}”. Please provide its exchange and full ticker.")

    def daily_move_summary(self, *, call_id: str | None = None) -> str:
        """Dated calculations for model context, revision and partial answers."""
        if self.identity_status != "locked" or not requested_daily_move(self.user_message):
            return ""
        historical_calls = {item["call_id"] for item in self._historical_observations}
        requested = _scan_symbols(self.user_message) | named_indices(self.user_message)
        if not requested:
            for item in self._identities.values():
                if item.status != "locked" or not item.symbol or not item.query:
                    continue
                name = re.escape(item.query)
                if item.query.isascii():
                    name = rf"(?<![A-Za-z0-9_.]){name}(?![A-Za-z0-9_.])"
                if re.search(name, self.user_message, re.I) and any(
                    exact_candidate_match(item.query, candidate)
                    for candidate in item.candidates
                    if _normalize_symbol(candidate.get("symbol")) == item.symbol
                ):
                    requested.add(item.symbol)
        daily_calls = self._daily_bar_calls - historical_calls
        if call_id is not None:
            daily_calls &= {call_id}
        identities = {item.symbol: item for item in self._identities.values()
                      if item.status == "locked" and item.symbol}
        return render_daily_moves(self.user_message, self._request_time, self._evidence,
                                  daily_calls, identities, requested)

    def _fallback_observations(self, is_zh: bool, *, dated_only: bool = False) -> str:
        """A bounded fact table rebuilt from structured evidence, not draft text."""
        by_symbol: dict[str, list[EvidenceRecord]] = {}
        allowed = self.authorized_symbols
        for record in self._comparable_price_records():
            if dated_only and (not record.timestamp or not record.source
                               or record.source.casefold() in {"auto", "unknown"}):
                continue
            if (record.symbol not in allowed or record.value is None
                    or not math.isfinite(float(record.value))):
                continue
            by_symbol.setdefault(record.symbol, []).append(record)

        def cell(value: Any) -> str:
            return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")[:100]

        rows = []
        for symbol, records in sorted(by_symbol.items())[:8]:
            # Prefer the closing/last-price field, but do not infer that an
            # intraday or aggregated bar is a completed daily close. Dates stay
            # exactly as returned and no currency conversion is attempted.
            preferred = [item for item in records if item.field in {"close", "price"}] or records
            latest = max(item.timestamp or "" for item in preferred)
            current = [item for item in preferred if (item.timestamp or "") == latest]
            chosen = current[-1]
            value = f"{float(chosen.value):g}" + (f" {chosen.currency}" if chosen.currency else "")
            rows.append("| " + " | ".join(map(cell, [symbol, chosen.field, value,
                chosen.timestamp or ("未提供" if is_zh else "not supplied"),
                chosen.source or chosen.tool])) + " |")
        if not rows:
            return ""
        header = "| 标的 | 字段 | 观测值 | 数据日期 | 来源 |" if is_zh else "| Instrument | Field | Observed value | Data date | Source |"
        return "\n".join([header, "|---|---|---:|---|---|", *rows])

    def persist(self) -> None:
        """Atomically persist the current structured ledger."""
        artifact_dir = self.run_dir / "artifacts"
        try:
            artifact_dir.mkdir(parents=True, exist_ok=True)
            path = artifact_dir / GROUNDING_ARTIFACT
            temp = path.with_suffix(path.suffix + ".tmp")
            payload = {
                "schema_version": 1,
                "updated_at": _utc_now(),
                "identity": self.identity_summary(),
                "session_symbols": sorted(self._session_symbols),
                "session_symbol_roots": sorted(self._session_symbol_roots),
                "evidence": [asdict(record) for record in self._evidence],
                "tool_failures": list(self._tool_failures),
                "analysis_completed": list(self._analysis_completed),
                **({"team_report_receipt": self._completed_team_report,
                    "team_observation_inventory": self._team_inventory} if self._completed_team_report else {}),
                "analysis_evidence": list(self._analysis_metrics),
                "validations": list(self._validations),
                "historical_observations": list(self._historical_observations),
            }
            temp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            temp.replace(path)
        except OSError:
            # Grounding decisions remain in memory; a read-only/broken artifact
            # directory must not crash the agent's error path.
            return

    def _seed_symbols(self, text: str, *, source: str) -> None:
        """Lock exact symbols explicitly supplied by a user."""
        for match in _CANONICAL_SYMBOL_RE.finditer(text or ""):
            symbol = _normalize_symbol(match.group(0))
            key = f"explicit:{symbol}"
            existing = self._identities.get(key)
            version = existing.version + 1 if existing else 1
            self._identities[key] = IdentityRecord(
                query=symbol,
                status="locked",
                symbol=symbol,
                venue=_infer_venue(symbol),
                instrument_type=_infer_instrument_type(symbol),
                currency=_infer_currency(symbol),
                source_tool_call_id=source,
                source=[source],
                version=version,
            )
            self._identity_required = True
            self._buffer_output = True

    def _begin_resolution(self, query: str, call_id: str) -> None:
        """Enter unresolved state before the resolver executes."""
        key = _query_key(query) or f"call:{call_id}"
        existing = self._identities.get(key)
        self._identities[key] = IdentityRecord(
            query=query,
            status="unresolved",
            source_tool_call_id=call_id,
            version=(existing.version + 1) if existing else 1,
        )
        self.persist()

    def _finish_failed_resolution(
        self,
        arguments: Mapping[str, Any],
        call_id: str,
    ) -> None:
        """Mark transport/business failure as invalidated, never not-found."""
        query = str(arguments.get("query") or "")
        key = _query_key(query) or f"call:{call_id}"
        existing = self._identities.get(key)
        self._identities[key] = IdentityRecord(
            query=query,
            status="invalidated",
            source_tool_call_id=call_id,
            version=(existing.version + 1) if existing else 1,
        )

    def _ingest_resolution(
        self,
        arguments: Mapping[str, Any],
        payload: dict[str, Any] | None,
        call_id: str,
    ) -> None:
        """Advance unresolved identity from a structured resolver result."""
        data = payload.get("data") if isinstance(payload, dict) else None
        data = data if isinstance(data, dict) else {}
        query = str(data.get("query") or arguments.get("query") or "")
        key = _query_key(query) or f"call:{call_id}"
        existing = self._identities.get(key)
        version = (existing.version + 1) if existing else 1

        if not isinstance(payload, dict) or payload.get("ok") is False:
            self._identities[key] = IdentityRecord(
                query=query,
                status="invalidated",
                source_tool_call_id=call_id,
                version=version,
            )
            return

        raw_candidates = data.get("candidates")
        candidates = [dict(item) for item in raw_candidates if isinstance(item, dict)] if isinstance(raw_candidates, list) else []
        resolver_candidates = candidates
        relevant_constraints = self.resolution_context.constraints_for(query)
        constraint_audit = [item.audit_record() for item in relevant_constraints]
        sources = data.get("sources") if isinstance(data.get("sources"), dict) else {}
        if not candidates:
            # "This entity does not exist" may only be concluded when every
            # source that could answer did answer. Counting two clean sources
            # instead was unreachable for a Chinese query — Yahoo cannot serve
            # one at all — so an entity that simply is not listed came back as
            # ``invalidated``, which blocks the run rather than answering it.
            # A source that skipped an unsupported query shape is not an outage.
            clean_sources = [
                str(name)
                for name, value in sources.items()
                if str(value).casefold() == "ok"
            ]
            failed_sources = [
                str(name)
                for name, value in sources.items()
                if str(value).casefold() != "ok"
                and not str(value).casefold().startswith("skipped")
            ]
            self._identities[key] = IdentityRecord(
                query=query,
                status="not_found" if clean_sources and not failed_sources else "invalidated",
                source_tool_call_id=call_id,
                source=clean_sources,
                candidates=[],
                resolution_constraints=constraint_audit,
                version=version,
            )
            return

        market_values = {
            item.value
            for item in relevant_constraints
            if item.dimension == "market" and item.explicit
        }
        if market_values:
            constrained = [
                candidate
                for candidate in candidates
                if candidate_market(candidate) in market_values
            ]
            if constrained:
                candidates = constrained
            else:
                # A mismatch with an explicit constraint must stay fail closed.
                # The candidate list may be truncated, so this is ambiguity,
                # not proof that the requested listing does not exist.
                self._identities[key] = IdentityRecord(
                    query=query,
                    status="ambiguous",
                    source_tool_call_id=call_id,
                    candidates=resolver_candidates,
                    resolution_constraints=constraint_audit,
                    version=version,
                )
                return

        chosen = None if data.get("unresolved_truncation") else self._choose_candidate(query, candidates)
        if chosen and payload.get("_require_exact_identity") and not exact_candidate_match(query, chosen):
            chosen = None
        if chosen is None:
            self._identities[key] = IdentityRecord(
                query=query,
                status="ambiguous",
                source_tool_call_id=call_id,
                candidates=resolver_candidates,
                resolution_constraints=constraint_audit,
                version=version,
            )
            return

        symbol = _normalize_symbol(chosen.get("symbol"))
        if not symbol:
            self._identities[key] = IdentityRecord(
                query=query,
                status="invalidated",
                source_tool_call_id=call_id,
                candidates=resolver_candidates,
                resolution_constraints=constraint_audit,
                version=version,
            )
            return

        # A query that already spells a canonical symbol is asserting one, so a
        # resolver answering with a different instrument contradicts it rather
        # than refining it. This generalizes the ``.SS``/``.SH`` alias check it
        # replaces: that one fired on one exchange's two spellings and stayed
        # silent on an actual cross-exchange swap, which is the case that
        # matters.
        asserted = _scan_symbols(query)
        explicit = qualified_symbol(query)
        if explicit:
            asserted.add(explicit)
        if asserted and symbol not in asserted:
            conflicting = list(candidates)
            conflicting.extend({"symbol": item, "source": ["query"]} for item in sorted(asserted))
            self._identities[key] = IdentityRecord(
                query=query,
                status="conflicting",
                source_tool_call_id=call_id,
                candidates=conflicting,
                resolution_constraints=constraint_audit,
                version=version,
            )
            return

        if existing and existing.status == "locked" and existing.symbol != symbol:
            conflicting = list(candidates)
            conflicting.insert(0, {"symbol": existing.symbol, "source": existing.source})
            self._identities[key] = IdentityRecord(
                query=query,
                status="conflicting",
                source_tool_call_id=call_id,
                candidates=conflicting,
                resolution_constraints=constraint_audit,
                version=version,
            )
            return

        source_names = []
        for value in [chosen.get("source"), *(chosen.get("also_from") or [])]:
            name = str(value or "").strip()
            if name and name not in source_names:
                source_names.append(name)
        venue = str(chosen.get("exchange") or chosen.get("market") or "").strip() or _infer_venue(symbol)
        self._identities[key] = IdentityRecord(
            query=query,
            status="locked",
            symbol=symbol,
            venue=venue,
            instrument_type=_infer_instrument_type(symbol, chosen.get("type")),
            currency=_infer_currency(symbol),
            source_tool_call_id=call_id,
            source=source_names,
            candidates=resolver_candidates,
            resolution_constraints=constraint_audit,
            version=version,
        )
        self._supersede_shortlists(symbol)

    def _supersede_shortlists(self, symbol: str) -> None:
        """Retire ambiguous shortlists that this lock has just answered.

        A screening query resolves to many candidates by design. Once one of
        them is locked by a later, narrower resolution, the earlier shortlist is
        answered rather than unresolved — leaving it ``ambiguous`` blocks every
        final answer in the run for the rest of the session (#955).

        Args:
            symbol: Canonical symbol locked by the current resolution.
        """
        for key, record in self._identities.items():
            if record.status != "ambiguous":
                continue
            offered = {
                _normalize_symbol(candidate.get("symbol")) for candidate in record.candidates
            }
            if symbol in offered:
                self._identities[key] = replace(
                    record, status="superseded", updated_at=_utc_now()
                )

    @staticmethod
    def _choose_candidate(
        query: str,
        candidates: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Choose only a unique or strongly corroborated resolver candidate.

        Candidates are collapsed onto their canonical symbol first. Two rows
        that differ only by a provider's suffix convention describe one listing,
        and counting them as rival candidates is what left every Shanghai query
        with two "exact" matches and therefore no choice at all.
        """
        by_symbol: dict[str, dict[str, Any]] = {}
        for candidate in candidates:
            by_symbol.setdefault(_normalize_symbol(candidate.get("symbol")), candidate)
        candidates = [candidate for candidate in by_symbol.values() if matches_instrument_kind(query, candidate)]
        if len(candidates) == 1:
            return candidates[0]
        exact = [row for row in candidates if exact_candidate_match(_normalize_symbol(query), row)]
        if exact or qualified_symbol(query):
            return exact[0] if len(exact) == 1 else None
        strong = [row for row in candidates if row.get("also_from") or row.get("cik")]
        if len(strong) == 1:
            return strong[0]
        return None

    def _authorize_private_company_skill(self) -> ToolAuthorization:
        """Keep private-company routing symmetric with locked listing evidence."""
        locked_listings = [
            record
            for record in self._identities.values()
            if record.status == "locked"
            and record.instrument_type in {"listed_security", "fund"}
        ]
        if locked_listings:
            return ToolAuthorization(
                allowed=False,
                error_code="identity_conflict",
                message=(
                    "A resolver has locked this entity to a listed security. Model memory "
                    "cannot replace that evidence with a private-company workflow."
                ),
                symbols=tuple(
                    record.symbol for record in locked_listings if record.symbol
                ),
            )
        if self.identity_status == "not_found" or not self._identity_required:
            return ToolAuthorization(allowed=True)
        return ToolAuthorization(
            allowed=False,
            error_code="identity_required",
            message=(
                "Private-company routing requires a completed resolver result with clean "
                "not_found status; current identity is unresolved, ambiguous, or invalidated."
            ),
        )

    @staticmethod
    def _is_private_company_skill(
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> bool:
        """Return whether this call selects a private-company skill."""
        if tool_name != "load_skill":
            return False
        name = str(arguments.get("name") or "").strip().casefold()
        return name in _PRIVATE_COMPANY_SKILL_NAMES or (
            "private" in name and "company" in name
        )

    @staticmethod
    def _extract_symbol_arguments(arguments: Mapping[str, Any]) -> list[str]:
        """Extract model-selected identities from well-known argument keys."""
        symbols: list[str] = []
        for key, value in arguments.items():
            if str(key).casefold() not in _SYMBOL_ARGUMENT_KEYS:
                continue
            values = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
            for item in values:
                if not isinstance(item, (str, int)):
                    continue
                symbol = _normalize_symbol(item)
                if symbol and symbol not in symbols:
                    symbols.append(symbol)
        return symbols

    def _track_session_symbols(
        self,
        arguments: Mapping[str, Any],
        result: str,
    ) -> None:
        """Widen the run's instrument surface from one succeeding tool call.

        Both sides of a successful call count. The result is the strong signal —
        a resolver shortlist, an OHLC panel, a filing index. The arguments are
        the weaker one, but a symbol the model handed to a tool that then
        succeeded has at least been exercised against a real system, whereas a
        symbol that surfaces for the first time in the final prose has been
        exercised against nothing. Failed calls are deliberately excluded, so a
        blocked or erroring call never launders an invented ticker.

        Bare symbol arguments are tracked separately as roots. Many tools take a
        bare ticker by contract, so a run that legitimately fetched ``AAPL``
        never writes ``AAPL.US`` into any argument or result. Without the root,
        the canonical spelling the rest of this module demands — see
        ``canonical_symbol_not_surfaced`` — would be the one spelling this gate
        rejects.

        Args:
            arguments: Exact normalized tool arguments.
            result: Full raw result, before model-context truncation.
        """
        if len(self._session_symbols) >= _MAX_TRACKED_SYMBOLS:
            return
        try:
            rendered_arguments = json.dumps(arguments, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            rendered_arguments = ""
        found = _scan_symbols(rendered_arguments) | _scan_symbols(result)
        room = _MAX_TRACKED_SYMBOLS - len(self._session_symbols)
        self._session_symbols.update(sorted(found)[:room])
        self._session_symbol_roots.update(
            symbol
            for symbol in self._extract_symbol_arguments(arguments)
            if "." not in symbol
        )

    def _record_tool_failure(self, tool_name: str, call_id: str, result: str) -> None:
        """Store structured unavailable evidence for failed business envelopes."""
        payload = _json_object(result) or {}
        self._tool_failures.append(
            {
                "call_id": call_id,
                "tool": tool_name,
                "status": "unavailable",
                "error_code": payload.get("error_code"),
                "message": str(payload.get("error") or payload.get("message") or "tool failed")[:500],
                "recorded_at": _utc_now(),
            }
        )

    def _ingest_market_data(
        self,
        arguments: Mapping[str, Any],
        payload: dict[str, Any] | None,
        call_id: str,
    ) -> None:
        """Convert full OHLCV payloads into source-linked evidence rows."""
        if payload is None:
            self._record_tool_failure("get_market_data", call_id, "malformed JSON result")
            return
        payload = receipt_bars(payload, arguments.get("codes"))
        requested_source = str(arguments.get("source") or "auto")
        if str(arguments.get("interval", "1D")).strip().upper() == "1D":
            self._daily_bar_calls.add(call_id)
        provenance = payload.get("_provenance")
        provenance = provenance if isinstance(provenance, dict) else {}
        for raw_symbol, raw_rows in payload.items():
            if str(raw_symbol).startswith("_"):
                continue
            symbol = _normalize_symbol(raw_symbol)
            rows = observed_rows(raw_rows)
            if not isinstance(rows, list):
                continue
            symbol_provenance = provenance.get(raw_symbol)
            actual_source = (
                str(symbol_provenance.get("source"))
                if isinstance(symbol_provenance, dict) and symbol_provenance.get("source")
                else requested_source
            )
            currency_conversion = (
                str(symbol_provenance.get("currency_conversion"))
                if isinstance(symbol_provenance, dict)
                and symbol_provenance.get("currency_conversion")
                else None
            )
            currency = _infer_currency(symbol)
            if isinstance(symbol_provenance, dict):
                declared = symbol_provenance.get("quote_currency")
                if isinstance(declared, str) and re.fullmatch(r"[A-Za-z]{2,6}", declared):
                    currency = declared
            for row in rows:
                if not isinstance(row, dict):
                    continue
                timestamp = next(
                    (str(row[key]) for key in _TIMESTAMP_FIELDS if row.get(key) is not None),
                    None,
                )
                for field_name, value in row.items():
                    normalized_field = str(field_name).casefold()
                    if normalized_field in _TIMESTAMP_FIELDS or not _is_number(value):
                        continue
                    self._evidence.append(
                        EvidenceRecord(
                            call_id=call_id,
                            tool="get_market_data",
                            symbol=symbol,
                            source=actual_source,
                            timestamp=timestamp,
                            field=normalized_field,
                            value=value,
                            status="observed",
                            currency=currency,
                            venue=_infer_venue(symbol),
                            currency_conversion=currency_conversion,
                        )
                    )
        unresolved = payload.get("_unresolved")
        if isinstance(unresolved, list):
            for raw_symbol in unresolved:
                symbol = _normalize_symbol(raw_symbol)
                self._evidence.append(
                    EvidenceRecord(
                        call_id=call_id,
                        tool="get_market_data",
                        symbol=symbol,
                        source=requested_source,
                        timestamp=None,
                        field="availability",
                        value=None,
                        status="unavailable",
                        currency=_infer_currency(symbol),
                        venue=_infer_venue(symbol),
                    )
                )

    def _ingest_generic_numeric(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        payload: dict[str, Any],
        call_id: str,
    ) -> None:
        """Flatten bounded numeric leaves from other market-sensitive tools."""
        for subject, unit, amount in reported_deal_prices(tool_name, payload):
            self._reported_deal_prices.setdefault((subject, unit), set()).add(amount)
        symbols = self._extract_symbol_arguments(arguments)
        symbol = symbols[0] if len(symbols) == 1 else None
        if symbol:
            symbol = (
                self._match_authorized_symbol(symbol, self.authorized_symbols) or symbol
            )
        source = str(payload.get("source") or tool_name)
        root_timestamp = None
        if tool_name == "get_options_chain":
            data = payload.get("data")
            returned = [payload.get("symbol"), payload.get("ticker")]
            if isinstance(data, dict):
                returned.extend([data.get("symbol"), data.get("ticker")])
            for envelope in (payload, data):
                if not isinstance(envelope, dict):
                    continue
                for name in ("quote", "underlying", "underlying_quote"):
                    quote = envelope.get(name)
                    if isinstance(quote, dict):
                        returned.extend([quote.get("symbol"), quote.get("ticker")])
            returned = [value for value in returned if value is not None]
            if (payload.get("ok") is not True or not symbol or not returned
                    or any(self._match_authorized_symbol(_normalize_symbol(value), {symbol}) != symbol
                           for value in returned)):
                self._record_tool_failure(tool_name, call_id, "Option-chain underlying identity does not match the request")
                return
        if tool_name == "technical_indicators":
            # This tool identifies one instrument and one pinned observation.
            # Do not attach another ticker's indicators to the caller's symbol.
            returned_symbol = self._match_authorized_symbol(_normalize_symbol(payload.get("symbol")), {symbol} if symbol else set())
            if payload.get("ok") is not True or not symbol or returned_symbol != symbol:
                self._record_tool_failure(tool_name, call_id, "Technical indicator identity or result is invalid")
                return
            identity = payload.get("read_identity")
            provenance = identity.get("provenance") if isinstance(identity, dict) else None
            if isinstance(provenance, dict) and isinstance(provenance.get("source"), str):
                source = provenance["source"]
            if isinstance(payload.get("latest_date"), str):
                root_timestamp = payload["latest_date"]
        remaining = _MAX_GENERIC_EVIDENCE
        timestamp_fields = (*_TIMESTAMP_FIELDS, "as_of")

        def visit(value: Any, path: str, timestamp: str | None = None) -> None:
            nonlocal remaining
            if remaining <= 0:
                return
            if _is_number(value):
                self._evidence.append(
                    EvidenceRecord(
                        call_id=call_id,
                        tool=tool_name,
                        symbol=symbol,
                        source=source,
                        timestamp=timestamp,
                        field=path or "value",
                        value=value,
                        status="observed",
                        currency=_infer_currency(symbol or ""),
                        venue=_infer_venue(symbol or ""),
                    )
                )
                remaining -= 1
                return
            if isinstance(value, dict):
                local_timestamp = next(
                    (
                        str(value[key])
                        for key in timestamp_fields
                        if value.get(key) is not None
                    ),
                    timestamp,
                )
                for key, item in value.items():
                    if str(key).casefold() in timestamp_fields:
                        continue
                    visit(
                        item,
                        f"{path}.{key}" if path else str(key),
                        local_timestamp,
                    )
            elif isinstance(value, list):
                for index, item in enumerate(value):
                    visit(item, f"{path}[{index}]", timestamp)

        visit(payload, "", root_timestamp)

    def _ingest_run_dir_ohlc_csvs(self) -> None:
        """Register OHLC rows from CSVs the run wrote via the bash workaround.

        The bash+yfinance escape hatch writes per-symbol OHLC CSVs into the run
        directory (e.g. ``data/raw/BYN_V.csv``) instead of returning them through
        ``get_market_data``. Those prices were genuinely observed tool output,
        but they never entered the ledger, so the final-answer gate rejected
        every one of them as ``numeric_claim_unavailable``. Scan the run dir for
        such CSVs and register their open/high/low/close/price rows as observed
        evidence, keyed to the symbol derived from the filename.

        Only files whose filename maps to a symbol already tracked in this run
        are accepted, so a stray CSV cannot mint new identity. Rows are bounded
        by ``_MAX_GENERIC_EVIDENCE`` and each file is ingested at most once.
        """
        if not self.run_dir.is_dir():
            return
        entitled = self._session_symbols | self.authorized_symbols
        if not entitled:
            return
        room = _MAX_GENERIC_EVIDENCE
        for path in sorted(self.run_dir.rglob("*.csv")):
            if room <= 0:
                return
            try:
                identity_key = f"{path.resolve()}:{path.stat().st_mtime_ns}"
            except (OSError, ValueError):
                continue
            if identity_key in self._ingested_csvs:
                continue
            self._ingested_csvs.add(identity_key)
            symbol = _symbol_from_csv_filename(path.stem)
            if not symbol or symbol not in entitled:
                continue
            try:
                with path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
                    rows = list(csv.DictReader(handle))
            except (OSError, UnicodeDecodeError, csv.Error):
                continue
            for row in rows:
                if room <= 0:
                    return
                if not isinstance(row, dict):
                    continue
                timestamp = next(
                    (
                        str(row[key]).strip()
                        for key in row
                        if str(key).strip().casefold() in _CSV_DATE_COLUMNS
                        and row[key] not in (None, "")
                    ),
                    None,
                )
                for key, value in row.items():
                    field_name = _CSV_PRICE_COLUMNS.get(
                        str(key).strip().casefold().replace(" ", "_")
                    )
                    if field_name is None:
                        continue
                    numeric = _coerce_csv_number(value)
                    if numeric is None:
                        continue
                    self._evidence.append(
                        EvidenceRecord(
                            call_id=f"csv:{path.name}",
                            tool="bash",
                            symbol=symbol,
                            source="yfinance",
                            timestamp=timestamp,
                            field=field_name,
                            value=numeric,
                            status="observed",
                            currency=_infer_currency(symbol),
                            venue=_infer_venue(symbol),
                        )
                    )
                    room -= 1

    def _validate_identity(self, content: str) -> list[dict[str, Any]]:
        """Validate aggregate state and listed/private contradictions."""
        issues: list[dict[str, Any]] = []
        status = self.identity_status
        # Two conditions, both load-bearing.
        #
        # ``self._identities`` — a run that never named an instrument has no
        # identity to get wrong. The trigger phrase is matched against the user
        # message, so "什么是市盈率估值法？" set identity_required and then failed
        # every draft it could ever produce, including the honest answer. This
        # relaxation invents no licence to guess: a figure still has to survive
        # ``_validate_price_claims``, and a figure attached to a symbol no tool
        # handled still has to survive ``_validate_unsourced_symbols``.
        #
        # ``ambiguous`` is deliberately absent. A shortlist is an answer, which
        # is why ``_RESOLUTION_INCOMPLETE_STATUSES`` already lets workflow
        # selection proceed on it (#955) — but the final answer stayed blocked,
        # so a screening run loaded its skill and was then refused a conclusion.
        # Consumers remain blocked on ambiguous in ``authorize_tool_call``, so
        # such a run still cannot fetch a quote to misattribute.
        if (
            self._identity_required
            and self._identities
            and status in {"unresolved", "conflicting", "invalidated"}
        ):
            issues.append(
                {
                    "code": "identity_not_locked",
                    "status": status,
                    "message": f"Instrument identity is {status}; a final market conclusion requires locked identity.",
                }
            )
        listed = [
            record
            for record in self._identities.values()
            if record.status == "locked"
            and record.instrument_type in {"listed_security", "fund"}
        ]
        if listed and _PRIVATE_ASSERTION_RE.search(content):
            symbols = sorted(record.symbol for record in listed if record.symbol)
            issues.append(
                {
                    "code": "listed_identity_relabelled_private",
                    "symbols": symbols,
                    "message": (
                        f"Locked listed identity {', '.join(symbols)} was relabelled as private/unlisted "
                        "without a conflicting resolver result."
                    ),
                }
            )
        return issues

    def _validate_unsourced_symbols(self, content: str) -> list[dict[str, Any]]:
        """Reject figures attached to an instrument no tool in this run handled.

        This is the mechanically decidable half of "what the tools did not
        return, you do not supply" (#886/#887). Naming a symbol is left alone —
        prose may legitimately mention an index or a peer — but the moment a
        clause pairs an unhandled canonical symbol with a figure, the figure has
        no possible origin other than model memory.

        Args:
            content: Candidate assistant answer.

        Returns:
            One issue per distinct unsourced symbol carrying figures.
        """
        issues: list[dict[str, Any]] = []
        reported: set[str] = set()
        for line in content.splitlines():
            for segment in _split_clauses(line):
                unknown = sorted(
                    symbol
                    for symbol in _scan_symbols(segment) - self._session_symbols - reported
                    if symbol.rsplit(".", 1)[0] not in self._session_symbol_roots
                )
                if not unknown or not self._has_instrument_figures(segment):
                    continue
                # Accept figures that are attributed to an external source
                # (e.g., "The paper reports a Sharpe ratio of 1.8.") rather
                # than model memory. Scoped to the clause: a line-level check
                # would let a citation in one clause launder an invented
                # sibling metric in the next.
                if _ATTRIBUTION_RE.search(segment):
                    continue
                for symbol in unknown:
                    reported.add(symbol)
                    issues.append(
                        {
                            "code": "unsourced_symbol_figures",
                            "symbol": symbol,
                            "claim": segment.strip()[:200],
                            "message": (
                                f"No tool call in this session passed in or returned {symbol}, "
                                "yet the answer attaches figures to it. Retrieve it, or report "
                                "it as not retrieved."
                            ),
                        }
                    )
        return issues

    @staticmethod
    def _has_instrument_figures(text: str) -> bool:
        """Ignore only structural dates and lookup counts, not instrument metrics.

        The price extractor masks RSI, percentages and prospective targets
        because those are not observed prices. They still require evidence
        when attached to an otherwise unhandled instrument.
        """
        masked = _normalize_numeric_typography(text)
        for pattern in (
            _MD_LIST_ITEM_RE, _CANONICAL_SYMBOL_RE, _TECHNICAL_WINDOW_RE, _LOCALIZED_DATE_RE,
            _DATE_RE, _SHORT_DATE_RE, _DASH_DATE_PAIR_RE,
            _CONTEXTUAL_DASH_DATE_RE, _DASH_DATE_RE, _ZONED_CLOCK_RE,
            _QUERY_RESULT_COUNT_RE, _SYMBOLIC_CLOSE_RETURN_RE,
            _DURATION_WITH_UNIT_RE,
        ):
            masked = pattern.sub(lambda match: " " * len(match.group(0)), masked)
        return _NUMBER_RE.search(masked) is not None

    def _validate_analysis_claims(self, content: str) -> list[dict[str, Any]]:
        """Reject backtest/analysis metrics with no kind-scoped evidence.

        #1336: after failed or deduplicated market-data calls the model may
        still present return-volatility / drawdown / probability figures as
        measured facts. A metric figure is legitimate only when the run's
        evidence contains the same *kind* of figure — recorded from a
        completed analysis result (backtest artifacts, factor/shadow/quantlib
        output) or from any successful tool's numeric output (e.g.
        ``portfolio_risk_xray``, flattened into ``_evidence``). Kind scoping
        is what keeps an observed price from standing in for an invented
        volatility figure. Definitional prose ("夏普比率大于 1.0 通常被认为
        较好"), explicitly forward-looking forecasts, and categorical
        historical-window facts without any window-producing analysis are
        handled separately here.

        Args:
            content: Candidate assistant answer.

        Returns:
            One issue per metric-bearing clause or table cell.
        """
        issues: list[dict[str, Any]] = []
        lines = content.splitlines()
        consumed: set[int] = set()
        price_records = self._comparable_price_records()
        yield_symbols = _scan_symbols(content) & _TREASURY_YIELD_SYMBOLS
        yield_symbol = next(iter(yield_symbols)) if len(yield_symbols) == 1 else None
        for header, rows, row_indices in self._pipe_tables(lines):
            consumed.update(row_indices)
            columns = [
                (cell, _metric_kind_for_text(cell), bool(_FORECAST_FRAME_RE.search(cell)))
                for cell in header
            ]
            has_kind_header = any(kind for _, kind, _ in columns)
            for row in rows:
                cells = row + [""] * (len(columns) - len(row))
                row_context = " | ".join(cells)
                if not has_kind_header:
                    # Generic header ("指标 | 数值", "Metric | Value"): a cell
                    # naming a metric kind is a row LABEL and claims exactly
                    # one adjacent value cell (right first — "label, value"
                    # order — then left, for value-first layouts). Validating
                    # every cell after the label would grab annotation columns
                    # ("备注 | 较去年提升 2%") that prose never attributes to
                    # the label; parity with the prose verdict is the bar.
                    row_kinds = [
                        (index, _metric_kind_for_text(cell))
                        for index, cell in enumerate(cells)
                        if _metric_kind_for_text(cell) is not None
                    ]
                    claimed: set[int] = set()
                    for label_index, row_kind in row_kinds:
                        if _annualized_value(cells[label_index]):
                            # "Volatility | 30.3% annualized" does not turn
                            # the value into an investment return. An explicit
                            # "annualized return" value keeps its own kind.
                            inherited = next((index for index in (label_index - 1, label_index + 1)
                                              if 0 <= index < len(cells)
                                              and not _METRIC_NARRATIVE_RE.search(cells[index])
                                              and _metric_kind_for_text(cells[index]) not in {None, "return"}), None)
                            if inherited is not None:
                                self._check_table_cell(
                                    cells[inherited], _metric_kind_for_text(cells[inherited]),
                                    cells[label_index], issues, context=row_context,
                                )
                                continue
                        # A label cell that smuggles its own measurement
                        # ("| 年化收益率 18.2% | - |") is prose-identical to
                        # "年化收益率为 18.2%" — validate the label's own
                        # numbers against its kind too.
                        self._check_table_cell(
                            cells[label_index], row_kind, cells[label_index], issues,
                            context=row_context,
                            condition_context=header[label_index],
                        )
                        if not _metric_row_label(cells[label_index]):
                            continue
                        # A forecast frame in the LABEL ("| 预计夏普比率 | 1.2 |")
                        # frames the claimed value clause-wide, exactly as prose
                        # exempts the whole clause and the metric-header path
                        # skips a forecast-framed column. Without this the generic
                        # path is stricter than both of its siblings.
                        label_is_forecast = bool(
                            _FORECAST_FRAME_RE.search(cells[label_index])
                        )
                        for value_index in (label_index + 1, label_index - 1):
                            if (
                                0 <= value_index < len(cells)
                                and value_index not in claimed
                                and _metric_kind_for_text(cells[value_index]) is None
                            ):
                                claimed.add(value_index)
                                if label_is_forecast:
                                    break
                                self._check_table_cell(
                                    cells[label_index], row_kind, cells[value_index], issues,
                                    context=row_context,
                                    condition_context=header[label_index],
                                )
                                break
                    continue
                for column_index, ((cell_text, kind, header_forecast), cell) in enumerate(zip(columns, cells)):
                    if kind is None or header_forecast:
                        continue
                    return_endpoints = None
                    if kind == "return" and column_index > 0 and re.search(
                        r"起点\s*(?:→|->|至)\s*终点|start\s*(?:→|->|to)\s*end", header[column_index - 1], re.IGNORECASE,
                    ):
                        return_endpoints = cells[column_index - 1]
                    self._check_table_cell(
                        cell_text, kind, cell, issues, context=row_context,
                        return_endpoints=return_endpoints,
                        return_symbol=self._symbol_for_claim(content, price_records),
                    )
        scenario_context = ""
        for index, line in enumerate(lines):
            if re.match(r"^\s*#{1,6}\s", line):
                scenario_context = line if _YIELD_CONDITION_RE.search(line) else ""
            if index in consumed:
                continue
            line_symbol = self._symbol_for_claim(line, price_records)
            for segment in _split_clauses(line):
                if _CATEGORICAL_WINDOW_RE.search(segment) and _NUMBER_RE.search(segment):
                    if not any(
                        entry.get("tool") in _ANALYSIS_WINDOW_TOOLS
                        for entry in self._analysis_completed
                    ):
                        match = _NUMBER_RE.search(segment)
                        issues.append(
                            {
                                "code": "analysis_claim_unavailable",
                                "claim": segment.strip()[:200],
                                "value": match.group(0) if match else None,
                                "message": (
                                    "No backtest completed in this session, yet the "
                                    "answer states a categorical historical-window "
                                    "fact. Mark the analysis as incomplete and omit "
                                    "this claim."
                                ),
                            }
                        )
                    continue
                if _DEFINITION_FRAME_RE.search(segment):
                    continue
                # Attributed figures ("The paper reports a Sharpe of 1.8",
                # or the marker in a neighbouring clause: "据研究显示，策略
                # 年化收益 18.2%") are citations, not invented measurements
                # — skip the gate.
                if _ATTRIBUTION_RE.search(segment):
                    continue
                if not (_ANALYSIS_METRIC_RE.search(segment) or _BOND_YIELD_RE.search(segment)):
                    continue
                if _FORECAST_FRAME_RE.search(segment):
                    continue
                measurements = _metric_measurements(segment, yield_symbol=yield_symbol)
                for kind in dict.fromkeys(kind for kind, _ in measurements):
                    unsupported = [value for metric, value in measurements if metric == kind
                                   and not self._analysis_value_observed(
                                       value, kind, context=segment,
                                       condition_context=f"{scenario_context}\n{line}", yield_symbol=yield_symbol)]
                    if not unsupported:
                        continue
                    if kind == "drawdown":
                        decline = self._price_decline_check(segment, unsupported, context=line)
                        if decline is not None:
                            if decline:
                                issues.append(self._price_decline_issue(segment, unsupported[0], decline))
                            continue
                # A return figure may be arithmetic on sourced inputs rather
                # than an invented backtest metric (#1338 review): an explicit
                # formula anchored to observed values, or growth between two
                # observed endpoints stated in the same line.
                    if kind == "return":
                        if _DERIVATION_RE.search(line) and self._is_explicit_derivation(
                            line, price_records, line_symbol
                        ):
                            continue
                        operands = self._observed_operands_in_line(
                            line, price_records, line_symbol
                        )
                        if len(operands) >= 2 and self._return_derived_from_observed(
                            unsupported, price_records, line_symbol, operands=operands
                        ):
                            continue
                    issues.append(self._analysis_issue(segment, unsupported[0], kind))
        return issues

    def _check_table_cell(
        self,
        label: str,
        kind: str | None,
        cell: str,
        issues: list[dict[str, Any]],
        *,
        context: str | None = None,
        condition_context: str = "",
        return_endpoints: str | None = None,
        return_symbol: str | None = None,
    ) -> None:
        """Reject one table cell whose numeric value is an unsupported metric.

        Shared by the metric-headed and generic-header (label, value) table
        paths. A forecast or definitional annotation exempts only that cell.

        Args:
            label: The metric label the value is attached to (header cell or
                row's first cell), for the issue claim text.
            kind: The resolved metric kind, already derived from ``label``.
            cell: One value cell to validate.
            issues: Accumulator for ``analysis_claim_unavailable`` issues.
        """
        if kind is None:
            return
        inherited = kind if cell != label and (
            _metric_row_label(label) or (_annualized_value(cell) and not _METRIC_NARRATIVE_RE.search(label))
        ) else None
        for segment in _split_clauses(cell):
            # Exempt only the framed clause, never an unrelated sibling claim.
            if _FORECAST_FRAME_RE.search(segment) or _DEFINITION_FRAME_RE.search(segment):
                continue
            measurements = _metric_measurements(segment, inherited)
            for local_kind in dict.fromkeys(metric for metric, _ in measurements):
                unsupported = [value for metric, value in measurements if metric == local_kind
                               and not self._analysis_value_observed(
                                   value, local_kind, context=f"{label}: {context or cell}",
                                   condition_context=f"{condition_context} {label}: {context or cell}")]
                if unsupported:
                    if (local_kind == "return" and return_endpoints is not None
                            and not re.search(r"年化|策略|组合|超额|\b(?:annualized|annualised|strategy|portfolio|excess|cagr)\b",
                                              f"{label} {segment}", re.IGNORECASE)):
                        detail = self._endpoint_return_check(segment, return_endpoints, return_symbol)
                        if detail:
                            issue = self._analysis_issue(f"{label}: {segment}", unsupported[0], local_kind)
                            issue.update(detail=detail, message=(
                                "A two-price return must use the adjacent row's two observed closing prices, "
                                "their exact dates and the same instrument. Show (end / start - 1) × 100% "
                                "and preserve its sign; correct or omit an unmatched input or percentage. "
                                f"Validation detail: {detail}."
                            ))
                            issues.append(issue)
                        continue
                    if local_kind == "drawdown":
                        decline_claim = segment if cell == label else f"{label}: {segment}"
                        decline = self._price_decline_check(
                            decline_claim, unsupported, context=context or cell,
                        )
                        if decline is not None:
                            if decline:
                                issues.append(self._price_decline_issue(f"{label}: {segment}", unsupported[0], decline))
                            continue
                    issues.append(self._analysis_issue(f"{label}: {segment}", unsupported[0], local_kind))

    def _endpoint_return_check(self, claim: str, endpoints: str, symbol: str | None) -> str:
        """Check one adjacent start→end table pair without borrowing other columns."""
        price = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
        date = r"(?:19|20)\d{2}[-/]\d{1,2}[-/]\d{1,2}"
        pattern = re.compile(
            rf"(?P<start_date>{date})\s*(?:收盘价?|close)?\s*(?P<start>{price})\s*"
            rf"(?:→|->|至|to)\s*(?P<end_date>{date})\s*(?:收盘价?|close)?\s*(?P<end>{price})(?![\d.])",
            re.IGNORECASE,
        )
        plain = endpoints.replace("**", "").replace("`", "")
        matches = list(pattern.finditer(plain))
        if len(matches) != 1:
            return "explicit_start_end_prices_and_full_dates_required"
        pair = matches[0]
        remainder = plain[:pair.start()] + " " * (pair.end() - pair.start()) + plain[pair.end():]
        if self._numbers_without_dates_or_percent(remainder):
            return "additional_unbound_endpoint_value"
        dates = [pair.group("start_date"), pair.group("end_date")]
        if tuple(map(int, re.split(r"[-/]", dates[0]))) > tuple(map(int, re.split(r"[-/]", dates[1]))):
            return "return_endpoint_dates_reversed"
        start, end = float(pair.group("start").replace(",", "")), float(pair.group("end").replace(",", ""))
        if start <= 0 or end <= 0:
            return "return_inputs_must_be_positive_prices"
        percentages = list(_DECLINE_PERCENT_RE.finditer(claim.replace("**", "").replace("`", "")))
        if len(percentages) != 1:
            return "one_signed_return_percentage_required"
        percentage = percentages[0]
        raw = percentage.group("number").replace(",", "")
        claimed = float(raw) * (-1 if percentage.group("sign") in {"-", "−"} else 1)
        computed = (end / start - 1) * 100
        if abs(claimed - computed) > 0.5 * 10 ** -len(raw.partition(".")[2]) + 1e-9:
            return "return_percentage_does_not_match_adjacent_inputs"
        explicit = _scan_symbols(endpoints)
        if len(explicit) > 1:
            return "return_endpoint_instrument_is_ambiguous"
        if explicit:
            symbol = next(iter(explicit))
        records = self._comparable_price_records()
        symbols = []
        for field_name, date_value, value in zip(("start", "end"), dates, (start, end)):
            decimals = len(pair.group(field_name).partition(".")[2])
            symbols.append({record.symbol for record in records
                            if record.symbol and (not symbol or record.symbol == symbol)
                            and record.value is not None and record.field == "close"
                            and _timestamp_matches_claim_date(record.timestamp, date_value)
                            and abs(float(record.value) - value) <= 0.5 * 10 ** -decimals + 1e-9})
        if len(symbols[0] & symbols[1]) != 1:
            return "dated_closes_for_one_same_instrument_required"
        return ""

    @staticmethod
    def _price_decline_issue(claim: str, value: str, detail: str) -> dict[str, Any]:
        return {
            "code": "analysis_claim_unavailable", "claim": claim.strip()[:200],
            "value": value, "kind": "drawdown", "detail": detail,
            "message": (
                "This is a claimed price decline from an observed high, not a strategy's maximum drawdown. "
                "In the same clause, state the instrument, observed current price and observed high, "
                "bind any dates to those inputs, and show (current / high - 1) × 100%. "
                "Use only those matching observations; omit the percentage if an input is unavailable. "
                f"Validation detail: {detail}."
            ),
        }

    def _price_decline_check(
        self, claim: str, measurements: Sequence[str], *, context: str = "",
    ) -> str | None:
        """Validate an explicit current/high ratio; return an error, '' or None.

        None leaves path-dependent drawdowns under the existing risk-metric
        gate. Only the two inputs literally written in this claim may ground
        a price decline. No ledger-wide pair search or document-wide implicit
        baseline can manufacture a matching percentage.
        """
        # _split_clauses normalizes numeric typography and grouping separators.
        # Search the same representation here so full-width parentheses cannot
        # make this clause miss its sentence and inherit a neighbour's date.
        claim = _THOUSANDS_SEPARATOR_RE.sub("", _normalize_numeric_typography(claim))
        context = _THOUSANDS_SEPARATOR_RE.sub("", _normalize_numeric_typography(context))
        if not _PRICE_DECLINE_RE.search(claim) or _PATH_DRAWDOWN_RE.search(claim):
            return None
        # A long report line may contain several complete sentences. Dates
        # in the next rebound sentence cannot qualify this decline's inputs.
        occurrence = context.find(claim)
        if occurrence >= 0:
            prior_stops = list(re.finditer(r"[。!?！？]", context[:occurrence]))
            next_stop = re.search(r"[。!?！？]", context[occurrence + len(claim):])
            start = prior_stops[-1].end() if prior_stops else 0
            end = occurrence + len(claim) + next_stop.start() if next_stop else len(context)
            context = context[start:end]
        if _PATH_DRAWDOWN_RE.search(context):
            return None
        plain = claim.replace("**", "").replace("`", "")
        formulas = list(_DECLINE_RATIO_RE.finditer(plain))
        if len(formulas) != 1:
            return "explicit_current_and_high_ratio_required"
        formula = formulas[0]
        before = plain[:formula.start()].rstrip().rstrip("(").rstrip()
        after = plain[formula.end():]
        # Do not accept a valid subexpression inside a different calculation.
        if re.search(r"[+−*/×÷-]\s*$", before):
            return "unsupported_price_decline_formula"
        tail = re.sub(r"^[\s)）]+", "", after)
        scale = re.match(r"^[*×]\s*100(?:[.][0]+)?(?![\d.])\s*[%％]?", tail)
        if scale:
            tail = re.sub(r"^[\s)）]+", "", tail[scale.end():])
        if re.match(r"[+−*/×÷\d-]", tail):
            return "unsupported_price_decline_formula"
        current_raw, high_raw = formula.group("current"), formula.group("high")
        current, high = float(current_raw.replace(",", "")), float(high_raw.replace(",", ""))
        if not 0 < current <= high:
            return "price_decline_requires_positive_current_not_above_high"
        percentages = list(_DECLINE_PERCENT_RE.finditer(plain))
        # A trailing × 100% is a scale, not a second claimed measurement.
        percentages = [item for item in percentages
                       if not re.search(r"[*×]\s*$", plain[:item.start()])]
        if len(percentages) != 1:
            return "one_explicit_decline_percentage_required"
        percentage = percentages[0]
        raw_percentage = percentage.group("number").replace(",", "")
        expected = (current / high - 1.0) * 100.0
        precision = len(raw_percentage.partition(".")[2])
        magnitude = float(raw_percentage)
        # Unsigned '回撤 23%' is a magnitude; an explicitly positive signed
        # change contradicts a lower current price.
        if (percentage.group("sign") == "+" and current < high
                or abs(magnitude - abs(expected)) > 0.5 * 10 ** -precision + 1e-9):
            return "decline_percentage_does_not_match_displayed_inputs"
        allowed = {current, high, magnitude}
        if scale:
            allowed.add(100.0)
        for raw in measurements:
            try:
                value = abs(float(raw.replace("−", "-").rstrip("%％")))
            except ValueError:
                return "unparsed_price_decline_measurement"
            if not any(abs(value - item) < 1e-9 for item in allowed):
                return "additional_unverified_drawdown_measurement"
        records = self._comparable_price_records()
        explicit_symbols = _scan_symbols(claim) or _scan_symbols(context)
        if len(explicit_symbols) > 1:
            return "price_decline_instrument_is_ambiguous"
        symbol = next(iter(explicit_symbols)) if explicit_symbols else None

        def matching(raw: str, value: float) -> list[EvidenceRecord]:
            decimals = len(raw.partition(".")[2])
            tolerance = 0.5 * 10 ** -decimals + 1e-9
            return [record for record in records if record.value is not None
                    and (not symbol or record.symbol == symbol)
                    and abs(float(record.value) - value) <= tolerance]

        current_records, high_records = matching(current_raw, current), matching(high_raw, high)
        if re.search(r"收盘高点|closing\s+(?:high|peak)", plain, re.IGNORECASE):
            high_records = [record for record in high_records if record.field == "close"]
        common_symbols = ({record.symbol for record in current_records if record.symbol}
                          & {record.symbol for record in high_records if record.symbol})
        if len(common_symbols) != 1:
            return "current_and_high_need_observations_for_one_same_instrument"
        symbol = next(iter(common_symbols))
        current_records = [record for record in current_records if record.symbol == symbol]
        high_records = [record for record in high_records if record.symbol == symbol]
        # Dates must qualify an explicitly written endpoint, never whichever
        # same-priced observation happens to be available on another date.
        dated_context = context or plain
        dated_context = _DECLINE_RATIO_RE.sub(" ", dated_context)
        dates: list[re.Match[str]] = []
        for pattern in (_DATE_RE, _LOCALIZED_DATE_RE, _SHORT_DATE_RE, _DASH_DATE_RE):
            for date in pattern.finditer(dated_context):
                if not any(date.start() < prior.end() and date.end() > prior.start() for prior in dates):
                    dates.append(date)
        for date in dates:
            boundaries_before = list(re.finditer(r"[,，;；。|]", dated_context[:date.start()]))
            boundary_after = re.search(r"[,，;；。|]", dated_context[date.end():])
            start = boundaries_before[-1].end() if boundaries_before else 0
            end = date.end() + boundary_after.start() if boundary_after else len(dated_context)
            values = self._numbers_without_dates_or_percent(dated_context[start:end])
            endpoints = [(value, observed) for value, observed in ((current, current_records), (high, high_records))
                         if any(abs(value - item) < 1e-9 for item in values)]
            if len(endpoints) != 1:
                return "date_must_be_bound_to_one_explicit_price_input"
            dated_records = [record for record in endpoints[0][1]
                             if _timestamp_matches_claim_date(record.timestamp, date.group(0))]
            if not dated_records:
                return "price_input_date_has_no_matching_observation"
            if endpoints[0][0] == current:
                current_records = dated_records
            else:
                high_records = dated_records
        def days(observations: Sequence[EvidenceRecord]) -> set[tuple[int, ...]]:
            return {tuple(map(int, match.groups())) for record in observations
                    if (match := _ISO_TIMESTAMP_RE.match(record.timestamp or ""))}
        if not any(high_day <= current_day for high_day in days(high_records)
                   for current_day in days(current_records)):
            return "observed_high_must_not_follow_current_price_date"
        return ""

    @staticmethod
    def _analysis_issue(claim: str, value: str, kind: str | None) -> dict[str, Any]:
        message = (
            "No matching observed bond yield exists for this instrument, maturity and date. "
            "Keep the exact Treasury symbol and rate type. For multiple values and dates, "
            "use one value/full-date pair per cell or equal-length ordered lists; "
            "do not apply one date to unrelated historical values. Retrieve the matching yield series or omit the figure."
            if kind == "yield" else
            "No supporting analysis evidence (a completed backtest result or observed risk metric) "
            "exists for this figure. Mark the analysis as incomplete and omit these figures."
        )
        return {"code": "analysis_claim_unavailable", "claim": claim.strip()[:200],
                "value": value, "kind": kind, "message": message}

    @staticmethod
    def _measure_numbers(text: str) -> list[str]:
        """Extract measurement-shaped numbers (decimal or percent) from a claim."""
        masked = _LOCALIZED_DATE_RE.sub(" ", text)
        masked = _DATE_RE.sub(" ", masked)
        masked = _SHORT_DATE_RE.sub(" ", masked)
        masked = _DASH_DATE_RE.sub(" ", masked)
        return [
            match.group(0).replace(" ", "").replace(",", "")
            for match in _MEASURE_NUMBER_RE.finditer(masked)
        ]

    @staticmethod
    def _pipe_tables(
        lines: Sequence[str],
    ) -> list[tuple[list[str], list[list[str]], list[int]]]:
        """Yield (header cells, row cells, row line indices) per pipe table."""
        tables: list[tuple[list[str], list[list[str]], list[int]]] = []
        index = 0
        while index < len(lines):
            if lines[index].count("|") < 2:
                index += 1
                continue
            block_start = index
            block: list[str] = []
            while index < len(lines) and lines[index].count("|") >= 2:
                block.append(lines[index])
                index += 1
            rows: list[list[str]] = []
            row_indices: list[int] = []
            for offset, block_line in enumerate(block[1:], start=1):
                cells = GroundingLedger._table_cells(block_line)
                if not cells or all(
                    _TABLE_SEPARATOR_RE.fullmatch(cell.strip()) for cell in cells
                ):
                    continue
                rows.append(cells)
                row_indices.append(block_start + offset)
            tables.append((GroundingLedger._table_cells(block[0]), rows, row_indices))
        return tables

    def _analysis_value_observed(
        self, raw: str, kind: str | None, *, context: str = "", condition_context: str = "",
        yield_symbol: str | None = None,
    ) -> bool:
        """Return True when a claim measurement matches kind-scoped evidence.

        Tools disagree on scale: ``compute_risk_xray`` returns fractions
        (annualized_vol 0.182, max_drawdown -0.094) while answers quote
        percents (18.2%, -9.4%). Try both the value and its percent scaling
        so an observed 0.182 grounds an 18.2% claim and vice versa. Drawdown
        sign conventions disagree too (positive vs negative fraction), so
        magnitude is compared for that kind. Only evidence of the claim's own
        kind counts: an observed price never grounds a volatility figure.
        """
        try:
            value = float(raw.replace("%", "").replace("％", "").replace(",", ""))
        except ValueError:
            return True
        if kind == "yield":
            return self._yield_value_observed(
                value, context, condition_context=condition_context, yield_symbol=yield_symbol,
            )
        symbols = _scan_symbols(context)
        symbol = next(iter(symbols)) if len(symbols) == 1 else None
        dates = set(_DATE_RE.findall(context))
        claim_date = next(iter(dates)) if len(dates) == 1 else None
        observed: list[float] = []
        for record in self._analysis_metrics:
            if record.get("metric") == kind and record.get("value") is not None:
                observed.append(float(record["value"]))
        for record in self._evidence:
            if record.status != "observed" or record.value is None:
                continue
            if symbol and record.symbol and record.symbol != symbol:
                continue
            if claim_date and not _timestamp_matches_claim_date(record.timestamp, claim_date):
                continue
            if _metric_kind_for_path(record.field) != kind:
                continue
            observed.append(float(record.value))
        candidates = {value, value / 100.0}
        if kind == "drawdown":
            candidates |= {abs(value), abs(value) / 100.0}

        def close(candidate: float, item: float) -> bool:
            return abs(candidate - item) <= max(abs(item) * 0.005, 1e-9)

        return any(close(candidate, item) for candidate in candidates for item in observed)

    @staticmethod
    def _conditional_yield_threshold(value: float, context: str, condition_context: str) -> bool:
        """Classify just a future threshold, never all rates in its sentence."""
        context = _THOUSANDS_SEPARATOR_RE.sub("", _normalize_numeric_typography(context))
        condition_context = _THOUSANDS_SEPARATOR_RE.sub("", _normalize_numeric_typography(condition_context))
        frame = condition_context or context
        occurrence = frame.find(context)
        if occurrence >= 0:
            before = list(re.finditer(r"[。!?！？]", frame[:occurrence]))
            after = re.search(r"[。!?！？]", frame[occurrence + len(context):])
            start = before[-1].end() if before else 0
            end = occurrence + len(context) + after.start() if after else len(frame)
            frame = frame[start:end]
        if not _YIELD_CONDITION_RE.search(frame):
            return False
        text = context.replace("**", "").replace("`", "")
        numbers = list(_MEASURE_NUMBER_RE.finditer(text))
        ranges = list(re.finditer(
            r"\d+(?:\.\d+)?\s*[%％]\s*[–—~-]\s*\d+(?:\.\d+)?\s*[%％]\s*(?:区间|范围|range)", text,
        ))
        threshold = False
        for index, number in enumerate(numbers):
            parsed = float(number.group(0).replace("%", "").replace("％", "").replace(",", ""))
            if abs(parsed - value) > 1e-9:
                continue
            previous = numbers[index - 1].end() if index else 0
            prefix = text[previous:number.start()]
            suffix = text[number.end():]
            local = prefix + suffix[:40]
            # Naming an observed historical anchor is a claim about the data,
            # even when that level later serves as a prospective threshold.
            if (_YIELD_OBSERVATION_RE.search(prefix)
                    or re.match(r"\s*(?:以上|以下|之上|之下|上方|下方)?\s*[（(][^）)]{0,30}"
                                + "(?:" + _YIELD_OBSERVATION_RE.pattern + ")", suffix, re.IGNORECASE)
                    or _DATE_RE.search(local) or _LOCALIZED_DATE_RE.search(local)
                    or _DASH_DATE_RE.search(local)):
                return False
            if (any(item.start() <= number.start() < item.end() for item in ranges)
                    or re.search(r"上方|下方|以上|以下|之上|之下", suffix[:12])
                    or re.search(r"(?:回落至|跌破|上破|站上|突破|低于|高于|靠拢|"
                                 r"below|above|under|over|cross(?:es)?|falls?\s+to|rises?\s+to)\s*$",
                                 prefix, re.IGNORECASE)):
                threshold = True
            elif re.search(r"(?:距|距离|阈值|threshold|distance\s+to)\s*$", prefix, re.IGNORECASE):
                pass
            else:
                return False
        return threshold  # References alone cannot manufacture a scenario.

    @staticmethod
    def _yield_dates_for_value(value: float, context: str) -> list[str] | None:
        """Bind ordered table values to ordered dates, not all to the first ISO date.

        None means a written date list cannot be assigned unambiguously. A
        missing date is different and remains an undated observation lookup.
        """
        pattern = re.compile(
            r"(?<![\d-])(?:(?:19|20)\d{2}[-/]\d{1,2}[-/]\d{1,2}"
            r"|(?:0?[1-9]|1[0-2])[-/](?:[12]\d|3[01]|0?[1-9]))(?![\d-])"
        )
        dates = list(pattern.finditer(context))
        if not dates:
            return []
        if len(dates) == 1:
            return [dates[0].group(0)]
        if "|" not in context:
            return None
        numeric_context = pattern.sub(lambda match: " " * len(match.group(0)), context)
        numbers = list(_MEASURE_NUMBER_RE.finditer(numeric_context))
        if len(numbers) != len(dates):
            return None
        years = {int(date.group(0)[:4]) for date in dates if _DATE_RE.fullmatch(date.group(0))}
        if len(years) != 1:
            # Different full years are fine only if every date states its year.
            if any(not _DATE_RE.fullmatch(date.group(0)) for date in dates):
                return None
        anchor = next((date.group(0) for date in dates if _DATE_RE.fullmatch(date.group(0))), None)
        anchor_parts = tuple(map(int, re.split(r"[-/]", anchor))) if anchor else None
        selected: list[str] = []
        for number, date in zip(numbers, dates):
            parsed = float(number.group(0).replace("%", "").replace("％", "").replace(",", ""))
            if abs(parsed - value) > 1e-9:
                continue
            date_value = date.group(0)
            if not _DATE_RE.fullmatch(date_value):
                if not anchor_parts or tuple(map(int, re.split(r"[-/]", date_value))) > anchor_parts[1:]:
                    return None  # Could refer to another year; request the full date.
                date_value = f"{anchor_parts[0]}-{date_value}"
            selected.append(date_value)
        return selected or None

    def _yield_value_observed(
        self, value: float, context: str, *, condition_context: str = "", yield_symbol: str | None = None,
    ) -> bool:
        """Treasury quote indices use percentage points, not a return fraction.

        Naming the issuer/maturity (or its exact index) is required. A matching
        RSI or a different country's/maturity's yield is never evidence.
        """
        if self._conditional_yield_threshold(value, context, condition_context):
            return True
        first_yield = _BOND_YIELD_RE.search(context)
        subject = context[:first_yield.end()] if first_yield else context
        if re.search(r"实际(?:收益率|利率)|实质(?:收益率|利率)|"
                     r"\breal\s+(?:treasury\s+|bond\s+)?yields?\b|"
                     r"\breal\s+treasury\b|inflation[- ]adjusted", subject, re.IGNORECASE):
            # The Yahoo Treasury indices below are nominal quotes, not real
            # yields. A real-yield series needs its own instrument and units.
            return False
        explicit = _scan_symbols(context) & _TREASURY_YIELD_SYMBOLS
        if len(explicit) > 1:
            return False
        if _NON_US_BOND_RE.search(context):
            return False
        tenors = _bond_tenors(context)
        symbol = next(iter(explicit)) if explicit else yield_symbol
        if symbol is None:
            if not re.search(r"美债|美国(?:国债|债券)|\b(?:u\.?s\.?\s+)?treasur(?:y|ies)\b", context, re.IGNORECASE):
                return False
            maturities = [candidate for candidate, allowed in _TREASURY_TENORS.items()
                          if tenors and tenors.issubset(allowed)]
            if len(maturities) != 1:
                return False
            symbol = maturities[0]
        elif tenors and not tenors.issubset(_TREASURY_TENORS[symbol]):
            # An exact ticker cannot override a contradictory named maturity.
            return False
        claim_dates = self._yield_dates_for_value(value, context)
        if claim_dates is None:
            return False
        matching_dates: set[str] = set()
        for record in self._evidence:
            if record.status != "observed" or record.value is None or record.symbol != symbol:
                continue
            if record.tool not in {"get_market_data", "technical_indicators"}:
                continue
            field_name = _price_field_for_path(record.field) or record.field
            expected_field = ("high" if re.search(r"高点|最高|\bhigh\b", context, re.IGNORECASE)
                              else "low" if re.search(r"低点|最低|\blow\b", context, re.IGNORECASE)
                              else "close")
            if field_name != expected_field:
                continue
            record_dates = {date for date in claim_dates if _timestamp_matches_claim_date(record.timestamp, date)}
            if claim_dates and not record_dates:
                continue
            observed = float(record.value)
            if math.isfinite(observed) and abs(value - observed) <= max(abs(observed) * .005, 1e-9):
                if not claim_dates:
                    return True
                matching_dates.update(record_dates)
        return bool(claim_dates) and set(claim_dates).issubset(matching_dates)

    def _observed_operands_in_line(
        self,
        line: str,
        records: Sequence[EvidenceRecord],
        symbol: str | None,
    ) -> list[float]:
        """Observed values that literally appear as numbers in this clause.

        This is the structural half of the derivation exemption. Keying it on
        a growth PHRASE ("从…到" / "from…to") made the gate stricter for every
        wording the list happened to miss, which is the same per-language
        drift that ``test_grounding_language_parity`` exists to stop: the
        Chinese "第一日收盘 100.0 美元，第二日收盘 112.4 美元，收益率 12.4%"
        states the identical derivation and was rejected. Requiring the
        operands themselves to be present and sourced is language-independent
        and strictly narrower than a phrase list, because a bare
        "cumulative return of 12.4%" carries no operands at all.
        """
        candidates = [record for record in records if record.value is not None]
        if symbol:
            candidates = [record for record in candidates if record.symbol == symbol]
        observed = {float(record.value) for record in candidates}
        if not observed:
            return []
        present: set[float] = set()
        for raw in self._numbers_without_dates_or_percent(line):
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            for candidate in observed:
                if abs(value - candidate) <= max(abs(candidate) * 1e-9, 1e-9):
                    present.add(candidate)
        return sorted(present)

    def _return_derived_from_observed(
        self,
        claimed: Sequence[str],
        records: Sequence[EvidenceRecord],
        symbol: str | None,
        *,
        operands: Sequence[float] | None = None,
    ) -> bool:
        """True when a return figure equals growth between observed endpoints.

        #1338 review: "AAPL.US 从 2026-08-03 的 100.0 涨到 2026-09-02 的
        112.4，区间收益率为 12.4%" states arithmetic on sourced inputs. Only
        an exact (±0.5%) match against a pair of observed values grounds the
        figure; the caller must already have verified the from/to frame, so a
        bare unanchored return claim never reaches here.
        """
        if operands is not None:
            observed = sorted(set(operands))
        else:
            candidates = [record for record in records if record.value is not None]
            if symbol:
                candidates = [
                    record for record in candidates if record.symbol == symbol
                ]
            observed = sorted({float(record.value) for record in candidates})
        if len(observed) < 2:
            return False
        values: list[float] = []
        for raw in claimed:
            try:
                values.append(float(str(raw).rstrip("%％")))
            except ValueError:
                continue
        for base in observed:
            for target in observed:
                if target == base:
                    continue
                derived = (target - base) / base
                for value in values:
                    if abs(value - derived) <= max(abs(derived) * 0.005, 1e-9):
                        return True
                    if abs(value - derived * 100.0) <= max(
                        abs(derived * 100.0) * 0.005, 1e-9
                    ):
                        return True
        return False

    def _validate_price_claims(self, content: str) -> list[dict[str, Any]]:
        """Check Markdown OHLC tables and price prose against observed records.

        Comparison runs against every observed quote in the run, whichever tool
        produced it. The provenance demands below stay keyed on ``get_market_data``
        evidence, whose ``source``/``currency``/venue fields are authoritative;
        a generic tool's fallback source is its own name, and requiring the
        answer to spell that out would reject correct prose.
        """
        records = self._comparable_price_records()
        lines = content.splitlines()
        headings = self._price_heading_subjects(lines, records)
        issues, table_lines = self._validate_price_tables(content, headings=headings)
        # A report names its subject once and then writes prose about it. Both
        # narrower scopes are tried first; this is the last resort, and it only
        # resolves when the whole answer names exactly one evidence symbol.
        document_mentions = self._price_symbol_mentions(content, records)
        document_symbols = {item[2] for item in document_mentions}
        document_symbol = next(iter(document_symbols)) if len(document_symbols) == 1 else None
        document_subject_seen = False
        has_price_claim = any(
            self._numbers_without_dates_or_percent(line)
            for index, line in enumerate(content.splitlines())
            if index in table_lines
        )
        paragraph_symbols: set[str | None] = set()
        for index, line in enumerate(lines):
            if not line.strip() or line.lstrip().startswith("#") or "|" in line:
                paragraph_symbols.clear()
            if index in table_lines or "|" in line:
                continue
            # Plain line wrapping does not end a paragraph's single subject.
            # A mixed-symbol paragraph cannot supply an implicit next-line one.
            preceding_symbol = next(iter(paragraph_symbols)) if len(paragraph_symbols) == 1 else None
            for scope in self._price_claim_scopes(line, records):
                segment, explicit_symbol, has_subject = scope.text, scope.symbol, scope.has_subject
                if has_subject and not segment:
                    # A sentence boundary closes the previous subject's scope.
                    # "美元指数 ...。技术上周收盘 ..." does not name DXY again.
                    preceding_symbol = None
                    paragraph_symbols.clear()
                    document_subject_seen = False
                    continue
                # Subject inheritance is directional. A later ^TNX must never
                # claim an earlier GLD price, and a subject-only clause may
                # introduce the next clause's "最低下探 ..." continuation.
                if has_subject:
                    preceding_symbol = explicit_symbol
                    paragraph_symbols.add(explicit_symbol)
                    if explicit_symbol and explicit_symbol == document_symbol:
                        document_subject_seen = True
                price_text, deal_issues = separate_deal_prices(segment, self._reported_deal_prices)
                issues.extend(deal_issues)
                if not (_PRICE_CONTEXT_RE.search(price_text) or _PRICE_EXTREMUM_CONTEXT_RE.search(price_text)):
                    continue
                # "100" in 纳指100 labels an instrument, not an observation.
                index_name = _INDEX_NAME_RE.get(explicit_symbol)
                if index_name:
                    price_text = index_name.sub(" ", price_text)
                values = self._direct_price_values(price_text)
                if not values:
                    continue
                has_price_claim = True
                symbol = explicit_symbol if has_subject else preceding_symbol or (
                    document_symbol if document_subject_seen else None
                )
                if not symbol and not has_subject and not paragraph_symbols:
                    symbol = headings[index]
                if not symbol and not has_subject:
                    # A unique quoted currency narrows the instrument without
                    # selecting whichever symbol happens to match the number.
                    # Require a trailing amount unit; "美元 102.893 之上" can
                    # describe the dollar index and is not an ETF USD quote.
                    currency_amounts = re.findall(
                        r"\d[\d,]*(?:\.\d+)?\s*(?:美元|美金|港元|欧元|日元|人民币|元|"
                        r"[A-Z]{3,5}\b)", segment,
                    )
                    currency_symbols = {
                        record.symbol for record in records
                        if record.symbol and record.currency
                        and any(self._currency_is_surfaced(record.currency, amount)
                                for amount in currency_amounts)
                    }
                    if len(currency_symbols) == 1:
                        symbol = next(iter(currency_symbols))
                derivation_conflicts = self._derivation_conflicts(segment, symbol)
                if derivation_conflicts:
                    issues.extend(derivation_conflicts)
                    continue
                if self._is_explicit_derivation(segment, records, symbol):
                    continue
                # NO attribution exemption here, deliberately. A paper's
                # Sharpe is a figure this run could never have observed, so
                # citing it is legitimate; a PRICE is exactly what this run
                # does observe, so "analysts say TSLA.US last traded at
                # 412.35" is the laundering shape this gate exists to catch —
                # adding a citation subject must not buy a fabricated quote a
                # way through. The exemption stays in the analysis gate only.
                for value in values:
                    issue = self._compare_price_claim(
                        value=value,
                        records=records,
                        field_name=scope.field,
                        date_value=scope.date,
                        symbol=symbol,
                        claim=segment.strip(),
                    )
                    if issue:
                        issues.append(issue)
        market_records = self._price_records()
        if has_price_claim and market_records:
            issues.extend(self._validate_price_provenance(content, market_records))
        return self._dedupe_issues(issues)

    @classmethod
    def _price_heading_subjects(
        cls, lines: list[str], records: Sequence[EvidenceRecord],
    ) -> list[str | None]:
        """Bind an explicitly named Markdown section until the next heading."""
        subject = None
        subjects = []
        for line in lines:
            title = line.strip()
            if (re.match(r"^#{1,6}\s", title)
                    or re.fullmatch(r"\*\*[^*。！？;；]{1,120}\*\*", title)):
                subject = cls._symbol_for_claim(title, records)
            subjects.append(subject)
        return subjects

    @staticmethod
    def _price_symbol_mentions(
        content: str, records: Sequence[EvidenceRecord],
    ) -> list[tuple[int, int, str | None]]:
        """Find explicit symbols and unique ticker aliases, preserving order.

        The alias GLD can name GLD.US only when no other observed venue shares
        that ticker. Ordinary currency words such as 美元 are never aliases for
        the dollar index; only its explicit name or ticker may bind it.
        """
        known = {record.symbol for record in records if record.symbol}
        mentions = [(match.start(), match.end(), _normalize_symbol(match.group(0)))
                    for match in _CANONICAL_SYMBOL_RE.finditer(content)]
        for match in _LABELLED_SECURITY_CODE_RE.finditer(content):
            code = match["code"]
            candidates = {symbol for symbol in known if symbol.split(".")[0] == code}
            # An unobserved bond cannot borrow the underlying stock's price.
            symbol = next(iter(candidates)) if len(candidates) == 1 else code
            mentions.append((match.start(), match.end(), symbol))
        for symbol in known.intersection(_INDEX_NAME_RE):
            mentions.extend((match.start(), match.end(), symbol)
                            for match in _INDEX_NAME_RE[symbol].finditer(content))
        aliases: dict[str, set[str]] = {}
        for symbol in known:
            for match in re.finditer(r"(?<![A-Za-z0-9_])" + re.escape(symbol)
                                     + r"(?![A-Za-z0-9_])", content, re.IGNORECASE):
                mentions.append((match.start(), match.end(), symbol))
            root = symbol.rsplit(".", 1)[0] if "." in symbol else symbol.lstrip("^")
            if re.fullmatch(r"[A-Z][A-Z0-9]{1,14}", root):
                aliases.setdefault(root, set()).add(symbol)
        if "DX-Y.NYB" in known:
            for alias in ("美元指数", "美指", "DXY"):
                aliases.setdefault(alias, set()).add("DX-Y.NYB")
        # Long canonical mentions take precedence over their embedded roots.
        occupied = [(start, end) for start, end, _ in mentions]
        for alias, symbols in aliases.items():
            pattern = r"(?<![A-Za-z0-9_^.])" + re.escape(alias) + r"(?![A-Za-z0-9_.])"
            for match in re.finditer(pattern, content):
                if any(match.start() < end and match.end() > start for start, end in occupied):
                    continue
                mentions.append((match.start(), match.end(), next(iter(symbols)) if len(symbols) == 1 else None))
        # A previously unseen bare ticker directly labelling a quote must not
        # inherit the preceding instrument merely because its price matches.
        occupied = [(start, end) for start, end, _ in mentions]
        bare_quote = re.compile(
            r"(?<![A-Za-z0-9_^.])([A-Z][A-Z0-9]{1,14})(?![A-Za-z0-9_.])"
            r"(?=\s*(?:的\s*)?(?:现价|价格|股价|收盘|开盘|报价|"
            r"(?i:price|quote|close|open)\b))"
        )
        for match in bare_quote.finditer(content):
            if match.group(1) in FIAT_CODES or _OTHER_METRIC_MARKER_RE.fullmatch(match.group(1)):
                continue
            if not any(match.start() < end and match.end(1) > start for start, end in occupied):
                mentions.append((match.start(), match.end(1), match.group(1)))
        return sorted(set(mentions), key=lambda item: (item[0], -item[1]))

    @classmethod
    def _price_claim_scopes(
        cls, line: str, records: Sequence[EvidenceRecord],
    ) -> list[_ScopedPriceText]:
        """Split mixed-symbol prose without borrowing a later clause's subject."""
        scopes: list[_ScopedPriceText] = []
        segments: list[str | None] = []
        for part in re.split(r"([。！？])", line):
            if part in {"。", "！", "？"}:
                segments.append(None)
            else:
                segments.extend(_split_clauses(part))
        for segment in segments:
            if segment is None:
                scopes.append(_ScopedPriceText("", has_subject=True))
                continue
            mentions = cls._price_symbol_mentions(segment, records)
            symbols = {item[2] for item in mentions}
            if len(symbols) <= 1:
                scopes.append(_ScopedPriceText(segment, next(iter(symbols)) if symbols else None, bool(mentions)))
                continue
            # In “A 与 B 的收盘分别为 X 与 Y” position, not price proximity,
            # assigns X to A and Y to B. Preserve the shared field and date.
            if len(mentions) == 2:
                first, second = mentions
                if (not segment[:first[0]].strip(" (（*")
                        and re.fullmatch(r"\s*(?:和|与|及|、)\s*", segment[first[1]:second[0]])):
                    pair = re.fullmatch(
                        r"\s*的?\s*(?:(?P<date>(?:\d{4}[-/])?\d{1,2}[-/]\d{1,2})\s*)?"
                        r"(?P<field>收盘价?|开盘价?|最高价?|最低价?)\s*分别(?:为|是)\s*"
                        r"(?P<first>\d+(?:\.\d+)?)\s*(?:与|和|及)\s*(?P<second>\d+(?:\.\d+)?)\s*[点)）]*",
                        segment[second[1]:],
                    )
                    if pair and all(item[2] for item in mentions):
                        for item, value in zip(mentions, ("first", "second")):
                            label = pair["field"]
                            scopes.append(_ScopedPriceText(f"{item[2]} {label} {pair[value]}", item[2], True,
                                                           _TABLE_FIELD_ALIASES[label], pair["date"]))
                        continue
            # Multiple explicit tickers in one clause establish separate local
            # scopes ("GLD price ... and ^VIX price ..."). Keep leading prose
            # unbound rather than guessing from a later ticker.
            if mentions[0][0]:
                scopes.append(_ScopedPriceText(segment[:mentions[0][0]]))
            for index, (start, _, symbol) in enumerate(mentions):
                end = mentions[index + 1][0] if index + 1 < len(mentions) else len(segment)
                scopes.append(_ScopedPriceText(segment[start:end], symbol, True))
        return scopes

    @staticmethod
    def _symbol_for_claim(
        content: str,
        records: Sequence[EvidenceRecord],
    ) -> str | None:
        """Use the same exact-symbol/unique-alias rules in prose and tables."""
        matches = {symbol for _, _, symbol
                   in GroundingLedger._price_symbol_mentions(content, records)}
        return next(iter(matches)) if len(matches) == 1 else None

    def _validate_price_provenance(
        self,
        content: str,
        records: Sequence[EvidenceRecord],
    ) -> list[dict[str, Any]]:
        """Require canonical symbol, actual source, and quote currency in output."""
        issues: list[dict[str, Any]] = []
        folded = content.casefold()
        symbols = sorted({record.symbol for record in records if record.symbol})
        # ``_scan_symbols`` canonicalizes, so an answer that writes Shanghai as
        # ``600519.SS`` still surfaces the ``600519.SH`` identity it names.
        written = _scan_symbols(content)
        mentioned = [
            symbol
            for symbol in symbols
            if symbol in written or symbol.casefold() in folded
        ]
        if not mentioned:
            issues.append(
                {
                    "code": "canonical_symbol_not_surfaced",
                    "symbols": symbols,
                    "message": (
                        "A price claim must surface its locked canonical symbol and venue suffix."
                    ),
                }
            )
        target_symbols = set(mentioned or (symbols if len(symbols) == 1 else []))
        target_records = [
            record
            for record in records
            if not target_symbols or record.symbol in target_symbols
        ]

        sources = sorted(
            {
                record.source
                for record in target_records
                if record.source and record.source.casefold() not in {"auto", "unknown"}
            }
        )
        missing_sources = [
            source
            for source in sources
            if not any(
                alias in folded
                for alias in _SOURCE_ALIASES.get(
                    source.casefold(), (source.casefold(),)
                )
            )
        ]
        if missing_sources:
            issues.append(
                {
                    "code": "data_source_not_surfaced",
                    "sources": missing_sources,
                    "message": (
                        "Price claims must name the actual data source: "
                        + ", ".join(missing_sources)
                        + "."
                    ),
                }
            )

        currencies = sorted(
            {record.currency for record in target_records if record.currency}
        )
        missing_currencies = [
            currency
            for currency in currencies
            if not self._currency_is_surfaced(currency, content)
        ]
        if missing_currencies:
            issues.append(
                {
                    "code": "currency_not_surfaced",
                    "currencies": missing_currencies,
                    "message": (
                        "Price claims must name their quote currency: "
                        + ", ".join(missing_currencies)
                        + "."
                    ),
                }
            )
        return issues

    @staticmethod
    def _currency_is_surfaced(currency: str, content: str) -> bool:
        """Return whether a quote currency or an unambiguous alias is visible."""
        folded = content.casefold()
        code = currency.upper()
        tokens = _CURRENCY_ALIASES.get(code, (currency.casefold(),))
        if any(token.casefold() in folded for token in tokens):
            return True
        return code == "CNY" and bool(_BARE_YUAN_RE.search(content))

    def _validate_price_tables(
        self,
        content: str,
        *,
        headings: list[str | None] | None = None,
    ) -> tuple[list[dict[str, Any]], set[int]]:
        """Validate field/date-specific claims in Markdown OHLC tables."""
        lines = content.splitlines()
        issues: list[dict[str, Any]] = []
        consumed: set[int] = set()
        index = 0
        records = self._comparable_price_records()
        if headings is None:
            headings = self._price_heading_subjects(lines, records)
        while index + 1 < len(lines):
            header = self._table_cells(lines[index])
            separator = self._table_cells(lines[index + 1])
            if not header or not separator or len(header) != len(separator):
                index += 1
                continue
            if not all(_TABLE_SEPARATOR_RE.match(cell.replace(" ", "")) for cell in separator):
                index += 1
                continue
            # A column label can carry the scope of a whole table, e.g.
            # "| ^IXIC 日期 | 收盘 |" or "| ^IXIC 11/23 字段 | 数值 |".
            # Multiple instruments in a header never supply a default symbol.
            header_labels = []
            header_symbols = set()
            column_symbols = {}
            column_dates = {}
            for position, cell in enumerate(header):
                label = cell
                mentions = self._price_symbol_mentions(cell, records)
                symbols = {symbol for _, _, symbol in mentions}
                header_symbols.update(symbols)
                if len(symbols) == 1:
                    column_symbols[position] = next(iter(symbols))
                for start, end, _ in reversed(mentions):
                    label = label[:start] + " " * (end - start) + label[end:]
                dates = _PRICE_HEADER_DATE_RE.findall(label)
                if len(dates) == 1:
                    column_dates[position] = dates[0]
                    label = _PRICE_HEADER_DATE_RE.sub("", label)
                header_labels.append(_strip_emphasis(label).strip().casefold())
            table_subject = headings[index]
            if header_symbols:
                table_subject = next(iter(header_symbols)) if len(header_symbols) == 1 else None
            field_columns = {
                position: _TABLE_FIELD_ALIASES[label]
                for position, label in enumerate(header_labels)
                if label in _TABLE_FIELD_ALIASES
            }
            value_columns = {
                position for position, label in enumerate(header_labels)
                if position > 0 and label in {"value", "reading", "数值", "读数"}
            }
            if not field_columns and not value_columns:
                index += 1
                continue
            date_column = next(
                (position for position, label in enumerate(header_labels) if label in _DATE_HEADERS),
                None,
            )
            symbol_column = next(
                (position for position, cell in enumerate(header) if cell.strip().casefold() in _SYMBOL_HEADERS),
                None,
            )
            consumed.update({index, index + 1})
            row_index = index + 2
            while row_index < len(lines):
                row = self._table_cells(lines[row_index])
                if not row or len(row) != len(header):
                    break
                date_value = row[date_column].strip() if date_column is not None else None
                if date_value:
                    date_tokens = _PRICE_HEADER_DATE_RE.findall(date_value)
                    if len(date_tokens) == 1:
                        date_value = date_tokens[0]
                symbol = (self._symbol_for_claim(row[symbol_column], records)
                          or _normalize_symbol(row[symbol_column])) if symbol_column is not None else None
                row_mentions = self._price_symbol_mentions(" | ".join(row), records)
                row_symbols = {item[2] for item in row_mentions}
                if symbol is None:
                    if len(row_symbols) == 1:
                        symbol = next(iter(row_symbols))
                    elif not row_symbols:
                        symbol = table_subject
                if field_columns:
                    consumed.add(row_index)
                for position, field_name in field_columns.items():
                    issues.extend(self._check_price_table_cell(
                        row[position], label=header[position], symbol=column_symbols.get(position, symbol),
                        date_value=date_value or column_dates.get(position),
                        field_name=None if field_name == "price" else field_name,
                        records=records,
                    ))
                for position in value_columns:
                    label = _strip_emphasis(row[position - 1])
                    cell = row[position]
                    if "转让" in label:
                        term = f"{label} {cell}"
                        remaining, deal_issues = separate_deal_prices(term, self._reported_deal_prices)
                        if remaining != term:
                            issues.extend(deal_issues)
                            cell = remaining[len(label) + 1:]
                            if not self._numbers_without_dates_or_percent(cell):
                                continue
                    if not _PRICE_CONTEXT_RE.search(label):
                        continue
                    # Price-like option/risk/return labels have different units.
                    # This branch checks only clearly labelled underlying quotes.
                    if re.search(r"期权|权利金|行权|波动|收益|回报|\b(?:options?|calls?|puts?|strikes?|premiums?|volatility|returns?)\b", label, re.I):
                        continue
                    consumed.add(row_index)
                    row_symbol = self._symbol_for_claim(label, records) or symbol
                    if row_symbol is None:
                        row_symbol = self._symbol_for_claim(" ".join(row), records)
                    dates = set(re.findall(r"\d{4}-\d{2}-\d{2}", " ".join(row)))
                    row_date = date_value or (next(iter(dates)) if len(dates) == 1 else None)
                    if not row_date and header_labels[position - 1] in {"field", "字段"}:
                        row_date = column_dates.get(position - 1)
                    labelled_fields = {
                        canonical for word, canonical in _TABLE_FIELD_ALIASES.items()
                        if canonical != "price" and (re.search(rf"\b{re.escape(word)}\b", label, re.I)
                                                     if word.isascii() else word in label)
                    }
                    row_field = next(iter(labelled_fields)) if len(labelled_fields) == 1 else None
                    issues.extend(self._check_price_table_cell(
                        cell, label=label, symbol=row_symbol, date_value=row_date,
                        field_name=row_field, records=records,
                    ))
                row_index += 1
            index = max(row_index, index + 1)
        return issues, consumed

    def _check_price_table_cell(self, cell: str, *, label: str, symbol: str | None,
                                date_value: str | None, field_name: str | None,
                                records: list[EvidenceRecord]) -> list[dict[str, Any]]:
        """Check a price cell without borrowing figures from its metadata cells."""
        claim = f"{label}: {cell}".strip()
        formula = False
        for equals in re.finditer("=", cell):
            left = re.search(r"([0-9.,+\-*/×÷()\s]+)$", cell[:equals.start()])
            if (left and len(left.group(1)) <= 1024 and _FORMULA_RESULT_RE.match(cell[equals.end():])
                    and self._evaluate_formula(left.group(1)) is not None):
                formula = True
                break
        if formula:
            # The explicit price label supplies the derivation context even
            # when a compact table omits words such as "calculated".
            formula_claim = "derived price: " + claim
            conflicts = self._derivation_conflicts(formula_claim, symbol)
            if conflicts:
                return [{**issue, "claim": claim} for issue in conflicts]
            if self._is_explicit_derivation(formula_claim, records, symbol):
                return []
            return [{"code": "numeric_claim_unavailable", "claim": claim, "symbol": symbol,
                     "field": "derivation", "message": "Price derivation lacks verified inputs or contains additional unverified quotes."}]
        if re.search(r"预测|预期|目标|支撑|阻力|止损|止盈|入场|\b(?:forecast|projected|target|support|resistance|stop|entry)\b", label, re.I):
            return []
        values = self._numbers_without_dates_or_percent(cell)
        if len(values) != 1:
            return []
        issue = self._compare_price_claim(value=values[0], records=records, field_name=field_name,
                                          date_value=date_value, symbol=symbol, claim=claim)
        return [issue] if issue else []

    @staticmethod
    def _table_cells(line: str) -> list[str]:
        """Split one Markdown table row, or return an empty list."""
        if "|" not in line:
            return []
        stripped = line.strip()
        if stripped.startswith("|"):
            stripped = stripped[1:]
        if stripped.endswith("|"):
            stripped = stripped[:-1]
        return [cell.strip() for cell in stripped.split("|")]

    def _compare_price_claim(
        self,
        *,
        value: float,
        records: list[EvidenceRecord],
        field_name: str | None,
        date_value: str | None,
        symbol: str | None,
        claim: str,
    ) -> dict[str, Any] | None:
        """Compare one unlabelled observed claim to the closest evidence value."""
        candidates = records
        if symbol:
            candidates = [record for record in candidates if record.symbol == symbol]
        symbols = sorted({record.symbol for record in candidates if record.symbol})
        if not symbol and len(symbols) == 1:
            symbol = symbols[0]
        if not symbol and len(symbols) > 1:
            return {
                "code": "numeric_claim_unavailable", "claim": claim,
                "detail": "price_subject_ambiguous",
                "value": value, "symbol": None, "field": field_name, "date": date_value,
                "message": "Price claim must identify one instrument; quotes from different instruments cannot be pooled.",
            }
        if field_name:
            candidates = [record for record in candidates if record.field == field_name]
        elif _REPORTED_CLOSE_RE.search(claim):
            # An unlabelled prose clause can still explicitly say "closed at".
            candidates = [record for record in candidates if record.tool != "get_ashare_quote"]
        if date_value:
            candidates = [
                record
                for record in candidates
                if record.timestamp
                and _timestamp_matches_claim_date(record.timestamp, date_value)
            ]
        if not candidates:
            return {
                "code": "numeric_claim_unavailable",
                "claim": claim,
                "value": value,
                "symbol": symbol,
                "field": field_name,
                "date": date_value,
                "message": f"Price claim {value:g} has no matching observed tool evidence.",
            }
        observed = [float(record.value) for record in candidates if record.value is not None]
        if any(abs(value - item) <= max(abs(item) * 0.005, 1e-9) for item in observed):
            return None
        return {
            "code": "numeric_claim_conflict",
            "claim": claim,
            "value": value,
            "symbol": symbol,
            "field": field_name,
            "date": date_value,
            "observed_min": min(observed),
            "observed_max": max(observed),
            "source_tool_call_ids": sorted({record.call_id for record in candidates}),
            "message": (
                f"Price claim {value:g} conflicts with observed {field_name or 'OHLC'} "
                f"evidence {min(observed):g}–{max(observed):g}."
            ),
        }

    def _price_records(self) -> list[EvidenceRecord]:
        """Return observed OHLC/price evidence only."""
        return [
            record
            for record in self._evidence
            if record.status == "observed"
            and record.field in _PRICE_FIELDS
            and record.value is not None
            and (record.tool != "get_options_chain" or _option_underlying_price_field(record.field) is not None)
        ]

    def _comparable_price_records(self) -> list[EvidenceRecord]:
        """Return every observed quote a numeric claim may be checked against.

        ``_price_records`` only sees fields already named ``open``/``close``/…,
        which in practice means ``get_market_data``. Quotes returned by the
        other market-sensitive tools are re-keyed onto the same canonical field
        so the contradiction check compares like with like instead of reporting
        the claim as unevidenced.

        Returns:
            Observed price evidence with canonical ``field`` values.
        """
        records = self._price_records()
        already_counted = {id(record) for record in records}
        for record in self._evidence:
            if id(record) in already_counted:
                continue
            if record.status != "observed" or record.value is None:
                continue
            field_name = (_option_underlying_price_field(record.field)
                          if record.tool == "get_options_chain" else _price_field_for_path(record.field))
            if field_name is None:
                continue
            records.append(replace(record, field=field_name))
        return records

    @staticmethod
    def _masked_candidate_text(text: str) -> str:
        """Mask every non-price digit run, preserving string length and offset.

        Each mask match is replaced by an equal-length run of spaces, so a
        number's offset in the returned string is its offset in ``text`` — the
        structural price-claim scan needs that alignment.
        """
        masked = _normalize_numeric_typography(text)
        for pattern in (
            _MD_LIST_ITEM_RE,
            _RATE_FORMULA_IDENTITY_RE,
            _SYMBOLIC_CLOSE_RETURN_RE,
            _LABELLED_SECURITY_CODE_RE,
            _CANONICAL_SYMBOL_RE,
            _TECHNICAL_WINDOW_RE,
            _LOCALIZED_DATE_RE,
            _DATE_RE,
            _SHORT_DATE_RE,
            _DASH_DATE_PAIR_RE,
            _CONTEXTUAL_DASH_DATE_RE,
            _TRAILING_DATE_RE,
            _DASH_DATE_RE,
            _ZONED_CLOCK_RE,
            _PERCENT_RANGE_RE,
            _PERCENTAGE_POINT_RE,
            _ORDER_LEVEL_RE,
            _AGGREGATE_AMOUNT_RE,
            _EARNINGS_PER_SHARE_RE,
            _LABELLED_SCORE_RE,
            _INDICATOR_VALUE_RE,
            _SIGNAL_VALUE_RE,
            _PROSPECTIVE_LEVEL_RE,
            _REFERENCE_LEVEL_RE,
            _SINCE_REFERENCE_RE,
            _LINE_REFERENCE_RE,
            _NUMBERED_HEADING_RE,
            _RATIO_RE,
            _FX_RATE_RE,
            _QUANTITY_WITH_UNIT_RE,
            _QUERY_RESULT_COUNT_RE,
            _PRICE_SAMPLE_COUNT_RE,
            _DURATION_WITH_UNIT_RE,
        ):
            masked = pattern.sub(lambda m: " " * (m.end() - m.start()), masked)
        for first, last in GroundingLedger._weighted_coefficient_spans(text):
            masked = masked[:first] + " " * (last - first) + masked[last:]
        return masked

    @staticmethod
    def _weighted_coefficient_spans(text: str) -> list[tuple[int, int]]:
        """Locate unitless weights in explicit probability-weighted equations.

        A small decimal is only masked when it multiplies a price-sized numeric
        operand within a parseable equation. A bare penny quote, price operands,
        and the equation's asserted output remain available for verification.
        """
        spans: list[tuple[int, int]] = []
        number = r"(?:\d+(?:\.\d+)?|\.\d+)"
        for equals in re.finditer("=", text):
            left = re.search(r"([0-9.,+\-*/×÷()\s]+)$", text[:equals.start()])
            right = _FORMULA_RESULT_RE.match(text[equals.end():])
            if not left or not right or len(left.group(1)) > 1024:
                continue
            prefix = text[max(0, left.start() - 100):left.start()]
            frames = list(_WEIGHT_CONTEXT_RE.finditer(prefix))
            if not frames:
                continue
            tail = prefix[frames[-1].end():]
            if (_OBSERVATION_BINDER_RE.search(tail.replace("≈", "").replace("=", ""))
                    or re.search(r"收盘|报价|已观测|\bobserved\b", tail, re.I)):
                continue
            if GroundingLedger._evaluate_formula(left.group(1)) is None:
                continue
            for pair in re.finditer(rf"(?P<a>{number})\s*[×*]\s*(?P<b>{number})", left.group(1)):
                a, b = float(pair["a"]), float(pair["b"])
                key = "a" if 0 <= a <= 1 < b else "b" if 0 <= b <= 1 < a else None
                if key is not None:
                    spans.append((left.start() + pair.start(key), left.start() + pair.end(key)))
        return spans

    @staticmethod
    def _numbers_without_dates_or_percent(text: str) -> list[float]:
        """Extract the numbers in a claim that could plausibly be prices.

        Digits that belong to a canonical symbol, a calendar date, an aggregate
        amount, a labelled score, a named indicator reading, a unit-bearing
        quantity, or a percentage are masked first. Left unmasked they are
        compared against observed OHLC ranges and reject a correct draft:
        ``000543.SZ`` alone contributes 543, and a well-formed verdict line
        contributes its confidence score and every moving-average window it
        names (#1001).

        Args:
            text: One claim segment or table cell.

        Returns:
            Candidate price values, in order of appearance.
        """
        masked = GroundingLedger._masked_candidate_text(text)
        values: list[float] = []
        for match in _NUMBER_RE.finditer(masked):
            tail = masked[match.end() :].lstrip()
            if tail.startswith(("%", "％")):
                continue
            try:
                values.append(float(match.group(0).replace(",", "")))
            except ValueError:
                continue
        return values

    @staticmethod
    def _direct_price_values(text: str) -> list[float]:
        """Numbers in a price segment that read as asserted observed values.

        ``_numbers_without_dates_or_percent`` returns every non-masked number;
        this further drops numbers that are formula operands rather than claims
        (#1354). For each surviving number, the span between the nearest
        preceding price-context word and the number decides:

        * a sentence boundary (``. ``/``! ``/``? ``) in the span — the number
          belongs to a later sentence the price word cannot reach ("close was
          210. In 2024 …" must not claim 2024);
        * otherwise, a closed formula marker in the span turns the number into
          an operand, unless an observation binder ("was", "at", 报收/收于/…) after
          the last marker re-attaches it to the price word.

        "close/SMA50 > 1" and "close above SMA50 and was 2500" are decided in
        opposite directions by the binder; "close was 2500" (no marker) stays
        a claim either way.
        """
        price_words = list(_PRICE_CONTEXT_RE.finditer(text))
        masked = GroundingLedger._masked_candidate_text(text)
        values: list[float] = []
        for match in _NUMBER_RE.finditer(masked):
            tail = masked[match.end() :].lstrip()
            if tail.startswith(("%", "％")):
                continue
            try:
                value = float(match.group(0).replace(",", ""))
            except ValueError:
                continue
            preceding = [w for w in price_words if w.end() <= match.start()]
            if preceding:
                span = text[preceding[-1].end() : match.start()]
                if _SENTENCE_BOUNDARY_RE.search(span):
                    continue
                markers = list(_FORMULA_MARKER_RE.finditer(span))
                if markers and not _OBSERVATION_BINDER_RE.search(
                    span[markers[-1].end() :]
                ):
                    continue
            values.append(value)
        return values

    @staticmethod
    def _derivation_conflicts(text: str, symbol: str | None) -> list[dict[str, Any]]:
        """Reject bad arithmetic even if its output happens to match a quote."""
        if not (_DERIVATION_RE.search(text) or _WEIGHT_CONTEXT_RE.search(text)):
            return []
        issues = []
        for equals in re.finditer("=", text):
            left = re.search(r"([0-9.,+\-*/×÷()\s]+)$", text[:equals.start()])
            right = _FORMULA_RESULT_RE.match(text[equals.end():])
            if not left or not right or len(left.group(1)) > 1024:
                continue
            if _RETURN_EQUALITY_RE.fullmatch(
                f"{left.group(1).strip()} = {right.group(1)}%"
            ) and re.match(r"\s*%", text[equals.end() + right.end():]):
                # The result is a percentage. Its printed precision is checked
                # by _return_arithmetic_conflicts, not a quote tolerance.
                continue
            evaluated = GroundingLedger._evaluate_formula(left.group(1))
            if evaluated is None:
                continue
            computed, _ = evaluated
            claimed = float(right.group(1).replace(",", ""))
            if abs(computed - claimed) > max(abs(computed) * .005, 1e-9):
                issues.append({
                    "code": "numeric_claim_conflict", "claim": text.strip(), "value": claimed,
                    "symbol": symbol, "field": "derivation", "computed_value": computed,
                    "message": f"Derived price {claimed:g} conflicts with the displayed formula result {computed:g}.",
                })
        return issues

    def _is_explicit_derivation(
        self,
        text: str,
        records: Sequence[EvidenceRecord],
        symbol: str | None,
    ) -> bool:
        """Allow only an arithmetically valid formula anchored to observed input."""
        if not (_DERIVATION_RE.search(text) or _WEIGHT_CONTEXT_RE.search(text)):
            return False
        candidates = list(records)
        if symbol:
            candidates = [record for record in candidates if record.symbol == symbol]
        candidate_symbols = {record.symbol for record in candidates if record.symbol}
        if not symbol and len(candidate_symbols) > 1:
            return False
        observed = [
            float(record.value) for record in candidates if record.value is not None
        ]
        if not observed:
            return False

        for equals in re.finditer(r"=", text):
            left = re.search(r"([0-9.,+\-*/×÷()\s]+)$", text[: equals.start()])
            right = _FORMULA_RESULT_RE.match(text[equals.end():])
            if not left or not right:
                continue
            evaluated = self._evaluate_formula(left.group(1))
            if evaluated is None:
                continue
            computed, inputs = evaluated
            try:
                claimed = float(right.group(1).replace(",", ""))
            except ValueError:
                continue
            if not any(
                abs(item - value) <= max(abs(value) * 0.005, 1e-9)
                for item in inputs
                for value in observed
            ):
                continue
            if abs(computed - claimed) <= max(abs(computed) * 0.005, 1e-9):
                end = equals.end() + right.end(1)
                remainder = text[:left.start()] + " " * (end - left.start()) + text[end:]
                # A valid formula cannot launder a second unverified quote in
                # the same clause. Keep the rest under normal price matching.
                if any(not any(abs(value - item) <= max(abs(item) * .005, 1e-9) for item in observed)
                       for value in self._direct_price_values(remainder)):
                    continue
                return True
        return False

    @staticmethod
    def _evaluate_formula(expression: str) -> tuple[float, list[float]] | None:
        """Evaluate a numeric ``+ - * /`` expression without executing code."""
        normalized = expression.replace("×", "*").replace("÷", "/").replace(",", "").strip()
        try:
            tree = ast.parse(normalized, mode="eval")
        except (SyntaxError, ValueError):
            return None
        inputs: list[float] = []

        def visit(node: ast.AST) -> float:
            if isinstance(node, ast.Expression):
                return visit(node.body)
            if isinstance(node, ast.Constant) and _is_number(node.value):
                value = float(node.value)
                inputs.append(value)
                return value
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
                value = visit(node.operand)
                return value if isinstance(node.op, ast.UAdd) else -value
            if isinstance(node, ast.BinOp) and isinstance(
                node.op,
                (ast.Add, ast.Sub, ast.Mult, ast.Div),
            ):
                left_value = visit(node.left)
                right_value = visit(node.right)
                if isinstance(node.op, ast.Add):
                    return left_value + right_value
                if isinstance(node.op, ast.Sub):
                    return left_value - right_value
                if isinstance(node.op, ast.Mult):
                    return left_value * right_value
                if right_value == 0:
                    raise ValueError("division by zero")
                return left_value / right_value
            raise ValueError("unsupported formula")

        try:
            value = visit(tree)
        except (TypeError, ValueError, ZeroDivisionError, OverflowError):
            return None
        if len(inputs) < 2 or not math.isfinite(value):
            return None
        return value, inputs

    @staticmethod
    def _dedupe_issues(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Remove duplicate validator findings while preserving order."""
        unique: list[dict[str, Any]] = []
        seen: set[str] = set()
        for issue in issues:
            key = json.dumps(issue, sort_keys=True, ensure_ascii=False, default=str)
            if key in seen:
                continue
            seen.add(key)
            unique.append(issue)
        return unique


__all__ = [
    "GROUNDING_ARTIFACT",
    "GroundingLedger",
    "IdentityConstraint",
    "IdentityRecord",
    "ResolutionContext",
    "ToolAuthorization",
    "ValidationResult",
]
