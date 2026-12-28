"""Cross-version acceptance of receipts, source settings and independent paper ledgers."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src.agent.grounding import GroundingLedger
from src.agent.recovery_evidence import PriorToolObservation
from src.config.accessor import get_env_config, reset_env_config
from src.config.gildata_features import feature_available
from src.config.limits import TOOL_RESULT_LIMIT
from src.market_observations import market_result_for_evidence, receipt_bars
from src.swarm.market_evidence import SwarmMarketEvidence
from src.tools.market_data_tool import MarketDataTool
from src.tools.path_utils import FileRoots

@pytest.mark.parametrize("symbol", ["600522.SH", "^IXIC", "GC=F", "ZZZ123.US"])
def test_large_market_receipt_keeps_evidence_across_hosts_and_replay(tmp_path, symbol):
    calendar = pd.bdate_range(end="2026-11-23", periods=300, name="trade_date")
    class Snapshots:
        def fetch(self, codes, start, end, interval):
            assert codes == [symbol]
            return {symbol: pd.DataFrame({
                "open": 100.0, "high": 101.0, "low": 99.0,
                "close": [100.] * 299 + [101.], "volume": 600,
            }, index=calendar)}

    roots = replace(FileRoots.from_config(get_env_config().api), runs=str(tmp_path))
    args = {"codes": [symbol], "start_date": "2025-01-01", "end_date": "2026-11-23",
            "interval": "1D", "max_rows": 0, "source": "yahoo"}
    result = MarketDataTool(roots=roots).execute(**args, loader_resolver=lambda _: Snapshots, run_dir=str(tmp_path))
    assert len(result) <= TOOL_RESULT_LIMIT
    visible = json.loads(result)
    assert symbol not in visible and visible["_summary"][symbol]["source_rows"] == 300
    evidence = market_result_for_evidence("get_market_data", result)
    assert len(json.loads(evidence)[symbol]) == 300
    assert market_result_for_evidence("other", result) is None
    assert market_result_for_evidence("get_market_data", str(result)) is None

    # A worker must not be able to replace the first-hand observation on disk.
    Path(visible["_result_file"]["path"]).write_text('{"forged": true}')
    collector = SwarmMarketEvidence()
    collector.capture("run", "reader", "task", "observation", args, evidence)
    [series] = collector.snapshot("run")
    assert len(series["bars"]) == 32
    assert series["bars"][-1]["close"] == 101.
    assert series["symbol"] == symbol and series["provenance"]["source"] == "yahoo"

    for raw, count in ((evidence, 300), (str(result), 2)):
        book = GroundingLedger(run_dir=tmp_path / f"ledger{count}", user_message=f"Analyze {symbol}")
        book.ingest_tool_result(tool_name="get_market_data", call_id="bars", arguments=args,
                                result=raw, success=True)
        prices = [record for record in book._comparable_price_records() if record.field == "close"]
        assert len(prices) == count and prices[-1].value == 101.
        assert {record.source for record in prices} == {"yahoo"}
        assert all(record.symbol == symbol for record in prices)

    if symbol == "^IXIC":
        book = GroundingLedger(run_dir=tmp_path / "wakeup", user_message="昨天 ^IXIC 的涨幅如何？")
        book._request_time = datetime(2026, 11, 24, 9, 44, tzinfo=timezone.utc)
        observed = PriorToolObservation(tool="get_market_data", arguments=args, result=str(result),
                                        call_id="bg", success=True, observed_at="2026-11-23T12:00:00Z",
                                        attempt_id="previous")
        assert book.ingest_background_observations((observed,))
        assert "+1.00%" in book.daily_move_summary()
        assert not book.validate_final_answer("^IXIC 收盘 99999 点，来源 yahoo。").valid


def test_summary_cannot_invent_symbols_metrics_or_provenance():
    receipt = {
        "_result_file": {"path": "/not/used"},
        "_provenance": {"AAA.US": {"source": "first"}},
        "_summary": {
            "AAA.US": {"provenance": {"source": "second"}, "last_rows": [{"close": 10}]},
            "BBB.US": {"provenance": {"source": "first"}, "last_rows": [{"close": 20}]},
            "CCC.US": {"provenance": {"source": "first"}, "statistics": {"low": 45}},
        },
    }
    panel = receipt_bars(receipt, ["AAA.US", "CCC.US"])
    assert not any(symbol in panel for symbol in ("AAA.US", "BBB.US", "CCC.US"))
    assert "BBB.US" not in panel["_provenance"]


@pytest.fixture
def isolated_client(tmp_path, monkeypatch):
    import api_server

    monkeypatch.setenv("VIBE_TRADING_HOME", str(tmp_path))
    for name in ("API_AUTH_KEY", "VIBE_TRADING_API_KEY", "GILDATA_TOKEN", "VIBE_TRADING_GILDATA_FEATURES",
                 "VIBE_TRADING_DESKTOP_SECURE_CREDENTIALS", "VIBE_TRADING_ENABLE_SCHEDULER",
                 "VIBE_TRADING_PAPER_AUTO_SETTLE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(api_server, "_API_KEY", "")
    monkeypatch.setattr(api_server, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(api_server, "LEGACY_ENV_PATH", tmp_path / "old.env")
    monkeypatch.setattr(api_server, "ENV_EXAMPLE_PATH", tmp_path / "example.env")
    reset_env_config()
    yield TestClient(api_server.app, client=("127.0.0.1", 50000))
    reset_env_config()


def test_optional_data_source_needs_both_secret_and_explicit_scope(isolated_client, tmp_path):
    token = "fixture-offline-no-network"
    url = "/settings/data-sources"
    path = tmp_path / ".env"
    path.write_text("HITHINK_FINANCE_API_KEY=preserved\n")
    assert not feature_available("market_quotes")
    response = isolated_client.put(url, json={"gildata_token": token})
    assert response.status_code == 200 and token not in response.text
    assert response.json()["gildata_token_configured"] and not feature_available("market_quotes")
    selected = isolated_client.put(url, json={"gildata_features": ["market_quotes", "fund_nav"]})
    assert selected.is_success and feature_available("market_quotes") and feature_available("fund_nav")
    assert not feature_available("shannon")
    assert token not in repr(get_env_config()) and token not in get_env_config().model_dump_json()
    assert "HITHINK_FINANCE_API_KEY=preserved" in path.read_text()
    assert isolated_client.put(url, json={"gildata_features": ["not_a_feature"]}).status_code == 422
    assert isolated_client.put(url, json={"clear_gildata_token": True}).is_success
    assert not feature_available("market_quotes") and token not in path.read_text()
    assert token not in isolated_client.get(url).text


def test_legacy_paper_store_is_untouched_by_v2_boot_and_reads(isolated_client, tmp_path):
    legacy = tmp_path / "paper-trading" / "accounts.db"
    legacy.parent.mkdir(exist_ok=True)
    legacy.write_bytes(b"old ledger that the new engine must never import")
    assert isolated_client.get("/api/paper-ledger/accounts").json() == []
    state = isolated_client.get("/api/automations").json()
    assert state["allowed"] is False and state["paper_allowed"] is False
    assert legacy.read_bytes() == b"old ledger that the new engine must never import"


def test_missing_native_pdf_backend_is_probed_once_across_report_types(tmp_path, monkeypatch):
    import builtins
    from concurrent.futures import ThreadPoolExecutor
    from src.channels.rich_text import render_email_pdf
    from src.shadow_account.reporter import _try_render_pdf
    from src.utils import pdf_backend

    attempts = []
    normal = builtins.__import__
    def probe(module, *args, **kwargs):
        if module == "weasyprint":
            attempts.append(module)
            raise OSError("native renderer unavailable")
        return normal(module, *args, **kwargs)

    monkeypatch.setattr(pdf_backend, "_WEASYPRINT_HTML", None)
    monkeypatch.setattr(builtins, "__import__", probe)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(lambda _: pdf_backend.weasyprint_html(), range(10))) == [None] * 10
    assert render_email_pdf("# 本地报告").startswith(b"%PDF")
    assert _try_render_pdf("<html></html>", tmp_path, "preview") == (None, "html-only")
    assert attempts == ["weasyprint"]


def test_thesis_actions_never_migrate_classic_memory(tmp_path, monkeypatch):
    from src.memory import theses
    from src.memory.persistent import PersistentMemory
    from src.scheduling import automation
    from src.tools.remember_tool import RememberTool

    monkeypatch.setenv("VIBE_TRADING_HOME", str(tmp_path))
    old = tmp_path / "memory"
    old.mkdir()
    (old / "MEMORY.md").write_text("Preserve this classic index\n")
    (old / "example.md").write_text("---\nname: example\ntype: project\n---\nOriginal")
    before = {p.name: p.read_bytes() for p in old.iterdir()}
    tool = RememberTool(PersistentMemory(memory_dir=old))
    monkeypatch.setattr(theses, "fetch_closes", lambda *a: ([(theses.utc_now().date(), 123)], "fixture"))
    receipt = json.loads(tool.execute(action="thesis", symbol="AAPL.US", reason="Expansion", invalidation="Contraction"))
    assert receipt["status"] == "ok", receipt
    assert receipt["entry_price"] == 123
    assert automation.snapshot(receipt["automation_id"])["tasks"][0]["kind"] == "thesis"
    assert (tmp_path / "research-memory" / "theses").is_dir()
    assert all((old / name).read_bytes() == data for name, data in before.items())
