"""Market tool status, retry hints, timeline previews and consecutive closes."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pandas as pd
import pytest

from src.agent.grounding import GroundingLedger
from src.agent.loop import _is_tool_success
from src.market_data import cap_rows, fetch_market_data_json
from src.market_observations import market_issue_preview, observed_rows
from src.swarm.market_evidence import SwarmMarketEvidence
from src.swarm.observation_inventory import latest_inventory
from src.swarm.worker import _is_error_result


def _read(codes, resolver, **options):
    return fetch_market_data_json(
        codes=codes, start_date="2026-11-20", end_date="2026-11-23",
        include_provenance=True, loader_resolver=resolver, **options,
    )


def _bar():
    return pd.DataFrame({"close": [9.0]}, index=pd.DatetimeIndex(["2026-11-20"], name="trade_date"))


def test_partial_success_keeps_healthy_symbols_and_explains_failed_sources():
    class Loader:
        def fetch(self, codes, *args, **kwargs):
            self.fetch_errors = {"MISSING.US": "network_failure"}
            return {"OK.US": _bar()} if "OK.US" in codes else {}

    text = _read(["OK.US", "MISSING.US"], lambda _: Loader, fallback_chain_provider=lambda s: [s, "yfinance"])
    data = json.loads(text)
    assert _is_tool_success(text) and not _is_error_result(text)
    assert data["OK.US"][0]["close"] == 9
    assert set(data["_diagnostics"]) == {"MISSING.US"}
    assert json.loads(market_issue_preview(text)) == {
        "market_issue": "network_failure", "sources": ["yahoo", "yfinance"], "missing": ["MISSING.US"]
    }


@pytest.mark.parametrize(("reason", "error_code"), [
    ("no_data", "market_data_unavailable"),
    ("unsupported_interval", "market_data_unavailable"),
    ("source_unavailable", "market_source_error"),
    ("invalid_data", "market_source_error"),
    ("network_failure", "market_source_error"),
])
def test_no_results_agrees_in_agent_and_team(reason, error_code):
    class Loader:
        def fetch(self, codes, *args, **kwargs):
            self.fetch_errors = dict.fromkeys(codes, reason)
            return {}

    text = _read(["^IXIC"], lambda _: Loader, max_fallback_attempts=1)
    assert not _is_tool_success(text) and _is_error_result(text)
    assert json.loads(text)["error_code"] == error_code
    assert json.loads(market_issue_preview(text))["market_issue"] == reason


def test_transport_errors_do_not_leak_and_fallback_drops_resolved_misses(caplog):
    class First:
        def fetch(self, *args, **kwargs):
            raise TimeoutError("injected private provider message")

    class Second:
        def fetch(self, codes, *args, **kwargs):
            return {codes[0]: _bar()}

    resolver = {"yahoo": First, "yfinance": Second}.__getitem__
    text = _read(["TEST.US"], resolver, max_fallback_attempts=1)
    assert "injected private" not in text + caplog.text
    assert json.loads(market_issue_preview(text))["market_issue"] == "network_failure"
    resolved = _read(["TEST.US"], resolver, fallback_chain_provider=lambda _: ["yahoo", "yfinance"])
    assert "_diagnostics" not in json.loads(resolved)
    assert market_issue_preview(resolved) is None
    assert json.loads(resolved)["_provenance"]["TEST.US"]["source"] == "yfinance"


def test_unrecognised_name_makes_no_provider_call_and_no_private_preview():
    text = _read(["name with spaces"], lambda _: pytest.fail("unrelated lookup"))
    assert json.loads(text)["_diagnostics"]["name with spaces"]["reason"] == "unknown_symbol"
    assert market_issue_preview(text) is None
    raw = {"_diagnostics": {"sk-sensitive": {"reason": "fetch_failed", "attempts": [
        {"source": "unregistered", "reason": "fetch_failed"}]}}}
    assert market_issue_preview(json.dumps(raw)) is None


def test_auto_intraday_skips_daily_only_and_keeps_last_resort():
    attempts = []

    def resolve(name):
        attempts.append(name)

        class Loader:
            def fetch(self, codes, *args, **kwargs):
                return {codes[0]: _bar()} if name == "yahoo" else {}
        return Loader

    text = _read(["600123.SH"], resolve, interval="5m", max_fallback_attempts=3)
    assert attempts == ["eastmoney", "tushare", "yahoo"]
    assert json.loads(text)["_provenance"]["600123.SH"]["fallback_used"] is True


@pytest.mark.parametrize("max_rows", [1, 2, 3])
def test_sampled_panels_preserve_previous_close_in_both_ledgers(tmp_path, max_rows):
    symbol = "^IXIC"
    bars = [
        {"trade_date": "2026-11-18", "close": 80},
        {"trade_date": "2026-11-19", "close": 90},
        {"trade_date": "2026-11-20", "close": 100},
        {"trade_date": "2026-11-23", "close": 105},
    ]
    panel = cap_rows(bars, max_rows)
    assert panel["last_rows"] == bars[-2:]
    assert observed_rows(panel)[-2:] == bars[-2:]
    assert observed_rows(panel).count(bars[-2]) == 1
    text = json.dumps({symbol: panel, "_provenance": {symbol: {"source": "yahoo"}}})
    book = GroundingLedger(run_dir=tmp_path, user_message="昨天 ^IXIC 涨了多少？")
    book._request_time = datetime(2026, 11, 24, 10, tzinfo=timezone.utc)
    args = {"codes": [symbol], "interval": "1D"}
    book.ingest_tool_result(tool_name="get_market_data", call_id="q", arguments=args, result=text, success=True)
    assert "+5.00%" in book.daily_move_summary()
    team = SwarmMarketEvidence()
    team.capture("r", "a", "t", "q", args, text)
    assert team.snapshot("r")[0]["bars"][-2:] == bars[-2:]


def test_team_preserves_intraday_timestamp_in_summary():
    stamp = "2026-11-24T10:30:00+08:00"
    team = SwarmMarketEvidence()
    team.capture("r", "a", "t", "q", {"codes": ["EXAMPLE"], "interval": "5m"}, json.dumps({
        "EXAMPLE": [{"trade_date": stamp, "close": 5}],
        "_provenance": {"EXAMPLE": {"source": "eastmoney"}},
    }))
    assert latest_inventory(team.snapshot("r"))[0]["date"] == stamp
