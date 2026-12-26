"""The parent uses actual worker observations, not text in committee reports."""

from __future__ import annotations

import copy
import json

import pytest

from src.agent.grounding import GroundingLedger
from src.providers.chat import LLMResponse, ToolCallRequest
from src.swarm.market_evidence import SwarmMarketEvidence
from src.tools.swarm_tool import SwarmTool


SYMBOL = "600522.SH"
FAKE = "SPOOF.US"
REPORT = f"The committee report mentions {FAKE} at 98765, a probability of 99.9%, and awaits another session."
RAW = {
    SYMBOL: [{"trade_date": "2026-11-24", "close": 21.86}],
    FAKE: [{"trade_date": "2026-11-24", "close": 98765}],
    "_provenance": {s: {"source": "tencent", "adjustment": "split_dividend"} for s in (SYMBOL, FAKE)},
}
ARGS = {"codes": [SYMBOL, FAKE], "start_date": "2026-11-24", "end_date": "2026-11-24", "interval": "1D"}


def observe(ledger, result):
    ledger.ingest_tool_result(tool_name="run_swarm", call_id="parent-call", arguments={},
                              result=json.dumps(result), success=True)


def test_swarm_launcher_worker_and_parent_ledger(tmp_path, monkeypatch):
    """Use the real launcher, scheduler, registry, worker, tool, file writer and ledger."""
    monkeypatch.setattr("src.swarm.presets.USER_PRESETS_DIR", tmp_path)
    monkeypatch.setattr("src.swarm.store.swarm_runs_root", lambda: tmp_path / "runs")
    monkeypatch.setattr("src.swarm.grounding.fetch_grounding_data", lambda *a: {})
    monkeypatch.setattr("src.tools.swarm_tool._POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr("src.tools.swarm_tool._max_wait_seconds", lambda: 12)
    monkeypatch.setattr("src.tools.market_data_tool.fetch_market_data_json", lambda **kwargs: json.dumps(RAW))
    preset = {
        "name": "quote_handoff", "agents": [{"id": "analyst", "role": "market analyst",
        "system_prompt": "Report the observed prices.", "tools": ["get_market_data", "write_file"],
        "max_retries": 0, "max_iterations": 4}], "tasks": [{"id": "research", "agent_id": "analyst",
        "prompt_template": "Obtain confirmed market prices."}],
    }
    (tmp_path / "quote_handoff.yaml").write_text(json.dumps(preset))

    class Script:
        def __init__(self, **kwargs):
            self.responses = iter([
                LLMResponse(content="", tool_calls=[ToolCallRequest("quote", "get_market_data", ARGS)]),
                LLMResponse(content="", tool_calls=[ToolCallRequest("write", "write_file",
                            {"path": "report.md", "content": REPORT})]),
                LLMResponse(content=REPORT),
            ])

        def stream_chat(self, *args, **kwargs):
            return next(self.responses)

        def close(self):
            pass

    monkeypatch.setattr("src.swarm.worker.ChatLLM", Script)
    result = json.loads(SwarmTool().execute(prompt=f"Analyse {SYMBOL}", preset_name="quote_handoff"))
    assert result["status"] == "completed", result
    assert FAKE in result["final_report"]
    ledger = GroundingLedger(run_dir=tmp_path / "parent", user_message=f"Analyse {SYMBOL}")
    observe(ledger, result)
    records = ledger._comparable_price_records()
    assert [(r.symbol, r.timestamp, r.field, r.value, r.source) for r in records] == [
        (SYMBOL, "2026-11-24", "close", 21.86, "tencent")]
    assert records[0].call_id == f"parent-call/{result['run_id']}/research/analyst/quote"
    assert ledger.authorized_symbols == {SYMBOL}
    assert FAKE not in ledger._session_symbols
    assert not ledger._analysis_metrics


@pytest.mark.parametrize("damage", ["different_run", "different_task", "different_worker",
                                     "unfinished", "task_failed", "no_source", "worker_file", "wrong_tool", "venue_swap"])
def test_out_of_scope_envelope_never_grants_price_evidence(tmp_path, damage):
    collector = SwarmMarketEvidence()
    collector.capture("swarm-one", "analyst", "research", "quote", ARGS, json.dumps(RAW))
    result = {"run_id": "swarm-one", "status": "completed", "final_report": REPORT,
              "tasks": [{"id": "research", "agent_id": "analyst", "status": "completed"}],
              "market_evidence": copy.deepcopy(collector.snapshot("swarm-one"))}
    first = result["market_evidence"][0]
    if damage == "different_run":
        result["run_id"] = "swarm-two"
    elif damage == "different_task":
        first["task_id"] = "another"
    elif damage == "different_worker":
        first["agent_id"] = "another"
    elif damage == "unfinished":
        result["wait_budget_exhausted"] = True
    elif damage == "task_failed":
        result["tasks"][0]["status"] = "failed"
    elif damage == "no_source":
        first["provenance"]["source"] = "auto"
    elif damage == "worker_file":
        first["provenance"]["source"] = "local"
    elif damage == "wrong_tool":
        first["tool"] = "read_file"
    else:
        first["provenance"]["resolved_symbol"] = "600522.SZ"
    ledger = GroundingLedger(run_dir=tmp_path, user_message=SYMBOL)
    observe(ledger, result)
    assert not ledger._evidence
    assert FAKE not in ledger._session_symbols


def test_collector_accepts_only_source_linked_returned_requested_rows():
    c = SwarmMarketEvidence()
    raw = copy.deepcopy(RAW)
    raw[SYMBOL] += [{"trade_date": "2026-11-25", "open": None, "close": float("nan")}, {"close": 44}]
    c.capture("r", "a", "t", "c", {"codes": [SYMBOL]}, json.dumps(raw))
    row, = c.snapshot("r")
    assert row["bars"] == RAW[SYMBOL]
    assert not c.snapshot("other")
    for failed in ({"ok": False}, {"skipped": True}, {"status": "error"}):
        c.capture("r", "a", "t", "q", ARGS, json.dumps({**RAW, **failed}))
    assert len(c.snapshot("r")) == 1


def _swarm_result(collector):
    return {"run_id": "swarm-one", "status": "completed", "final_report": "Team report delivered.",
            "tasks": [{"id": "research", "agent_id": "analyst", "status": "completed"}],
            "market_evidence": collector.snapshot("swarm-one")}


def test_quotes_wait_for_an_independent_exact_identity_without_authorizing_worker_symbols(tmp_path):
    collector = SwarmMarketEvidence()
    symbol = "^SECTORINDEX.US"
    args = {"codes": [symbol, FAKE], "interval": "1M"}
    quote = {s: [{"trade_date": "2025-03-21", "close": 4.848}] for s in args["codes"]}
    quote["_provenance"] = {s: {"source": "yfinance"} for s in args["codes"]}
    collector.capture("swarm-one", "analyst", "research", "observed", args, json.dumps(quote))
    ledger = GroundingLedger(run_dir=tmp_path, user_message="评估这一行业的周期")
    observe(ledger, _swarm_result(collector))

    assert {r["series_id"] for r in ledger.team_inventory_for_model()} == {symbol, FAKE}
    assert not ledger._evidence
    assert not ledger.authorized_symbols

    def resolve(call):
        ledger.ingest_tool_result(tool_name="search_symbol", arguments={"query": "Sector index"},
                                  call_id=call, success=True, result=json.dumps({"ok": True, "data": {
                                      "candidates": [{"symbol": "^SECTORINDEX", "name": "Sector index",
                                                      "type": "index", "source": "yahoo"}]}}))
    resolve("locked")
    resolve("locked-again")
    assert ledger.authorized_symbols == {"^SECTORINDEX"}
    assert [(r.symbol, r.value, r.timestamp) for r in ledger._comparable_price_records()] == [
        ("^SECTORINDEX", 4.848, "2025-03-21")]
    assert FAKE not in ledger._session_symbols


def test_public_series_inventory_is_typed_dated_and_visible_in_final_answer(tmp_path):
    from src.tools.fred_macro_tool import FredMacroTool
    from src.tools.cot_positions_tool import CotPositionsTool

    c = SwarmMarketEvidence()
    public = {"ok": True, "source": "fred", "source_url": "https://fred.stlouisfed.org/series/UNRATE",
              "data": {"series_id": "UNRATE", "title": "Unemployment rate", "frequency": "monthly",
                       "observations": [{"date": "2025-05-01", "value": None},
                                        {"date": "2025-04-01", "value": 3.5}], "unit": "percent"}}
    feed = FredMacroTool()
    c.capture_public("swarm-one", "analyst", "research", "fred1", feed, {"series_id": "UNRATE"}, json.dumps(public))
    for invalid in ({**public, "ok": False}, {**public, "skipped": True}, {**public, "source": "news"},
                    {**public, "data": {**public["data"], "series_id": "DGS10"}},
                    {**public, "data": {**public["data"], "observations": [{"date": "2025-04-01", "value": None}]}}):
        c.capture_public("swarm-one", "analyst", "research", "bad", feed, {"series_id": "UNRATE"}, json.dumps(invalid))
    c.capture_public("swarm-one", "analyst", "research", "search", CotPositionsTool(), {"market": "corn"},
                     json.dumps({"ok": True, "status": "select_contract", "candidates": [{"contract_code": "002602"}]}))
    ledger = GroundingLedger(run_dir=tmp_path, user_message="委员会怎样看经济？")
    observe(ledger, _swarm_result(c))
    row, = ledger.team_inventory_for_model()
    assert (row["series_id"], row["date"], row["value"], row["call_id"]) == ("UNRATE", "2025-04-01", 3.5, "fred1")
    assert not ledger.authorized_symbols and not ledger._comparable_price_records()
    ledger.validate_final_answer("本次运行均无可用数据源。")
    facts = ledger.verified_facts_for_revision()
    assert "UNRATE" in facts and "3.5 percent" in facts and "2025-04-01" in facts
    assert "UNRATE" in ledger.safe_fallback(allow_team_excerpt=True)
    for draft in ["本次运行均无可用数据源。", "UNRATE 数据缺失。", "No observations for UNRATE."]:
        assert any(i["code"] == "team_observation_conflict" for i in ledger.validate_final_answer(draft).issues)
    for draft in ["未获得该基金的当日净申赎。", "UNRATE 的日内高低点不可得。", "UNRATE has no intraday data."]:
        assert not any(i["code"] == "team_observation_conflict" for i in ledger.validate_final_answer(draft).issues)


def test_parallel_roles_do_not_exhaust_unique_series_capacity():
    from src.swarm.market_evidence import MAX_SERIES

    c = SwarmMarketEvidence()
    for index in range(MAX_SERIES * 2):
        c.capture("swarm-one", "analyst", "research", f"call_{index}", {"codes": [SYMBOL]}, json.dumps(RAW))
    c.capture("swarm-one", "analyst", "research", "new", {"codes": [FAKE]}, json.dumps(RAW))
    assert {row["symbol"] for row in c.snapshot("swarm-one")} == {SYMBOL, FAKE}


def test_original_grouped_denial_and_genuinely_missing_metrics_do_not_share_a_verdict(tmp_path):
    c = SwarmMarketEvidence()
    symbol = "^TNX.US"
    raw = {symbol: [{"trade_date": "2026-11-25", "close": 4.848}],
           "_provenance": {symbol: {"source": "yfinance"}}}
    c.capture("swarm-one", "analyst", "research", "yields", {"codes": [symbol]}, json.dumps(raw))
    book = GroundingLedger(run_dir=tmp_path, user_message="评估 600522.SH")
    observe(book, _swarm_result(c))
    original = ("官方美元指数、名义长端利率、盈亏平衡通胀、期货持仓拥挤度（COT）、央行购金吨数、"
                "ETF 申赎净额、以及该仓位与现有组合的相关性与贝塔，本次运行均无可用数据源。")
    assert any(i["code"] == "team_observation_conflict" for i in book.validate_final_answer(original).issues)
    assert not book._comparable_price_records()
    text = book.verified_facts_for_revision()
    assert symbol in text and "yfinance" in text and "2026-11-25" in text and "4.848" not in text
    for gap in ["单只ETF申赎与账户持仓，本次运行均无可用数据源。", "实物交割量、融资余额，本次运行均无可用数据源。",
                "日本10年期国债收益率，本次运行均无可用数据源。", "本席未单独复核 ^TNX.US 数据。"]:
        assert not any(i["code"] == "team_observation_conflict" for i in book.validate_final_answer(gap).issues)


def test_unique_cot_name_result_with_empty_code_retains_field_and_dates():
    from src.tools.cot_positions_tool import CotPositionsTool

    c = SwarmMarketEvidence()
    payload = {"ok": True, "source": "cftc", "source_url": "https://publicreporting.cftc.gov/resource/example",
               "data": {"series_id": "002602", "title": "Corn managed money net futures positions",
                        "field": "managed_money_net", "unit": "contracts", "frequency": "weekly",
                        "observations": [{"date": "2026-11-17", "value": -301}]}}
    c.capture_public("r", "analyst", "a", "c", CotPositionsTool(), {"contract_code": " ", "market": "Corn"},
                     json.dumps(payload))
    row, = c.snapshot("r")
    assert row["observation"]["field"] == "managed_money_net"
    assert row["observation"]["value"] == -301


def test_downstream_chair_receives_host_measurement_and_revises_before_publication(tmp_path, monkeypatch):
    from src.tools.fred_macro_tool import FredMacroTool

    monkeypatch.setattr("src.swarm.presets.USER_PRESETS_DIR", tmp_path)
    monkeypatch.setattr("src.swarm.store.swarm_runs_root", lambda: tmp_path / "runs")
    monkeypatch.setattr("src.swarm.grounding.fetch_grounding_data", lambda *a: {})
    monkeypatch.setattr("src.tools.swarm_tool._POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr("src.tools.swarm_tool._max_wait_seconds", lambda: 12)
    env = {"ok": True, "source": "fred", "source_url": "https://fred.stlouisfed.org/series/INDPRO",
           "data": {"series_id": "INDPRO", "title": "Industrial production", "unit": "Index",
                    "frequency": "monthly", "observations": [{"date": "2026-02-01", "value": 106.4}]}}
    monkeypatch.setattr(FredMacroTool, "execute", lambda self, **kwargs: json.dumps(env))
    preset = {
        "name": "series_handoff", "agents": [
            {"id": "analyst", "role": "macroeconomist", "system_prompt": "Read industrial production.",
             "tools": ["get_macro_series"], "max_retries": 0, "max_iterations": 4},
            {"id": "chair", "role": "synthesis", "system_prompt": "Write the committee's synthesis.",
             "tools": ["write_file"], "max_retries": 0, "max_iterations": 6},
        ], "tasks": [
            {"id": "measure", "agent_id": "analyst", "prompt_template": "Read production."},
            {"id": "combine", "agent_id": "chair", "depends_on": ["measure"],
             "input_from": {"macro_notes": "measure"}, "prompt_template": "Summarize coverage."},
        ],
    }
    (tmp_path / "series_handoff.yaml").write_text(json.dumps(preset))
    corrected = "The industrial production index was observed by the researcher; portfolio weights were not supplied."
    captured = []

    class Script:
        def __init__(self, **kwargs):
            self.turn = 0

        def stream_chat(self, messages, **kwargs):
            self.turn += 1
            if "macroeconomist" in messages[0]["content"]:
                if self.turn == 1:
                    return LLMResponse(content="", tool_calls=[ToolCallRequest(
                        "official", "get_macro_series", {"series_id": "INDPRO"})])
                return LLMResponse(content="The role finished its macro research and has no additional comments.")
            if self.turn == 1:
                captured.append(next(m["content"] for m in messages if m["content"].startswith("## Observed series")))
                return LLMResponse(content="", tool_calls=[ToolCallRequest(
                    "wrong-file", "write_file", {"path": "report.md", "content": "Industrial production is unavailable."})])
            if self.turn == 2:
                captured.append(messages[-1]["content"])
                return LLMResponse(content="", tool_calls=[ToolCallRequest(
                    "right-file", "write_file", {"path": "report.md", "content": corrected})])
            return LLMResponse(content=corrected)

        def close(self):
            pass

    monkeypatch.setattr("src.swarm.worker.ChatLLM", Script)
    result = json.loads(SwarmTool().execute(prompt="Summarize the economy", preset_name="series_handoff"))
    assert result["status"] == "completed", result
    assert "INDPRO" in captured[0] and "106.4" in captured[0]
    assert "team_observation_conflict" in captured[1]
    assert result["final_report"] == corrected
    row, = result["observation_inventory"]
    assert row["series_id"] == "INDPRO" and row["task_id"] == "measure"
