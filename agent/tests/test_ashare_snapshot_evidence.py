"""A current trade receipt never supplies a completed bar or new symbol authority."""

import json

import pytest

from src.agent.grounding import GroundingLedger
from src.providers.chat import LLMResponse, ToolCallRequest
from src.swarm.market_evidence import SwarmMarketEvidence
from src.swarm.observation_inventory import latest_inventory
from src.tools.ashare_quote_tool import AShareQuoteTool
from src.tools.swarm_tool import SwarmTool

CODE = "600522.SH"
STAMP = "2026-11-24T10:07:02+08:00"


def snapshot(**fields):
    return {"ok": True, "source": "hithink", "market": "a_share", "data": {
        "code": CODE, "as_of": STAMP, "currency": "CNY", "last_price": 21.86,
        "prev_price": 21.50, "price_change_ratio_pct": 1.67, **fields,
    }}


def collect(receipts, result, call_id="snap", **kwargs):
    receipts.capture_snapshot("run", "analyst", "read", call_id, {"code": CODE, **kwargs}, json.dumps(result))


def handoff(ledger, receipts):
    ledger.ingest_tool_result(
        tool_name="run_swarm", arguments={}, call_id="parent", success=True,
        result=json.dumps({
            "run_id": "run", "status": "completed", "final_report": "Research complete.",
            "tasks": [{"id": "read", "agent_id": "analyst", "status": "completed"}],
            "market_evidence": receipts,
        }),
    )


@pytest.mark.parametrize("result", [
    snapshot(as_of=None), snapshot(as_of="2026-11-24"), snapshot(as_of="2026-11-24T10:07:02"),
    snapshot(as_of="2026-13-24T10:07:02+08:00"), snapshot(code="600522.SZ"),
    snapshot(code="002798.SZ"), snapshot(last_price=True), snapshot(last_price=0),
    snapshot(last_price=float("nan")), snapshot(currency="USD"),
    snapshot() | {"ok": False}, snapshot() | {"status": "error"}, snapshot() | {"skipped": True},
    snapshot() | {"source": "local"}, snapshot() | {"source": "auto"},
])
def test_unverified_quote_cannot_supply_price_or_coverage(tmp_path, result):
    collector = SwarmMarketEvidence()
    collect(collector, result)
    assert not collector.snapshot("run")
    ledger = GroundingLedger(run_dir=tmp_path, user_message=CODE)
    ledger.ingest_tool_result(tool_name="get_ashare_quote", arguments={"code": CODE}, call_id="direct",
                              success=True, result=json.dumps(result))
    assert not ledger._comparable_price_records()


@pytest.mark.parametrize("source", ["hithink", "tencent"])
@pytest.mark.parametrize("via_team", [True, False])
def test_trade_observations_remain_snapshots(tmp_path, source, via_team):
    ledger = GroundingLedger(run_dir=tmp_path, user_message=f"昨天 {CODE} 涨幅如何？")
    result = snapshot(close=123.4) | {"source": source}
    if via_team:
        collector = SwarmMarketEvidence()
        collect(collector, result)
        handoff(ledger, collector.snapshot("run"))
        row, = ledger.team_inventory_for_model()
        assert (row["field"], row["date"], row["frequency"], row["value"]) == ("last_price", STAMP, "snapshot", 21.86)
    else:
        ledger.ingest_tool_result(tool_name="get_ashare_quote", arguments={"code": CODE}, call_id="direct",
                                  success=True, result=json.dumps(result))
    quote, = ledger._comparable_price_records()
    assert quote.call_id == ("parent/run/read/analyst/snap" if via_team else "direct")
    assert (quote.tool, quote.source, quote.timestamp, quote.field, quote.value) == (
        "get_ashare_quote", source, STAMP, "price", 21.86,
    )
    assert ledger.validate_final_answer(f"{CODE} 现价 21.86 元。").valid
    assert ledger.validate_final_answer(f"{CODE} 现价 21.86 元（非收盘价）。").valid
    assert ledger.validate_final_answer(f"{CODE} price 21.86 CNY (not the official close).").valid
    assert not ledger.validate_final_answer(f"{CODE} 收盘 21.86 元。").valid
    assert not ledger.validate_final_answer(f"{CODE} closed at 21.86 CNY.").valid
    assert not ledger.validate_final_answer(f"{CODE} 盘中价格 123.4 元。").valid
    assert ledger._daily_bar_calls == set()
    assert not ledger.daily_move_summary()


def test_shared_quote_waits_for_exact_identity_and_is_checked_again_at_handoff(tmp_path):
    collector = SwarmMarketEvidence()
    collect(collector, snapshot(), source="tencent")
    assert not collector.snapshot("run")
    collect(collector, snapshot())
    receipts = collector.snapshot("run")
    ledger = GroundingLedger(run_dir=tmp_path, user_message="分析这个公司")
    handoff(ledger, receipts)
    assert not ledger.authorized_symbols and not ledger._comparable_price_records()
    assert ledger.team_inventory_for_model()[0]["series_id"] == CODE
    ledger.ingest_tool_result(
        tool_name="search_symbol", call_id="resolve", success=True, arguments={"query": CODE},
        result=json.dumps({"ok": True, "data": {"candidates": [
            {"symbol": CODE, "name": "中天科技", "type": "stock", "source": "eastmoney"},
        ]}}),
    )
    assert [r.symbol for r in ledger._comparable_price_records()] == [CODE]
    for modified in [snapshot(as_of=None)["data"], snapshot(code="600522.SZ")["data"]]:
        next_ledger = GroundingLedger(run_dir=tmp_path, user_message=CODE)
        handoff(next_ledger, [receipts[0] | {"snapshot": modified}])
        assert not next_ledger._evidence and not next_ledger.team_inventory_for_model()


def test_same_source_keeps_latest_timestamp_and_other_sources_or_daily_bars_are_independent():
    c = SwarmMarketEvidence()
    collect(c, snapshot())
    collect(c, snapshot(as_of="2026-11-24T01:59:00+00:00", last_price=55.0), call_id="stale")
    collect(c, snapshot() | {"source": "tencent"}, call_id="tencent")
    c.capture("run", "analyst", "read", "bars", {"codes": [CODE]}, json.dumps({
        CODE: [{"trade_date": "2026-11-23", "close": 21.50}], "_provenance": {CODE: {"source": "hithink"}},
    }))
    items = latest_inventory(c.snapshot("run"))
    assert {(row["call_id"], row["field"]) for row in items} == {
        ("snap", "last_price"), ("tencent", "last_price"), ("bars", "close"),
    }


def test_swarm_worker_passes_snapshot_to_chair_without_making_it_a_close(tmp_path, monkeypatch):
    monkeypatch.setattr("src.swarm.presets.USER_PRESETS_DIR", tmp_path)
    monkeypatch.setattr("src.swarm.store.swarm_runs_root", lambda: tmp_path / "runs")
    monkeypatch.setattr("src.swarm.grounding.fetch_grounding_data", lambda *a: {})
    monkeypatch.setattr("src.tools.swarm_tool._POLL_INTERVAL_SECONDS", .01)
    monkeypatch.setattr("src.tools.swarm_tool._max_wait_seconds", lambda: 12)
    monkeypatch.setattr(AShareQuoteTool, "execute", lambda self, **kw: json.dumps(snapshot()))
    preset = {
        "name": "snapshot_handoff", "agents": [
            {"id": "analyst", "role": "snapshot reader", "system_prompt": "Read the exact trade.",
             "tools": ["get_ashare_quote"], "max_retries": 0, "max_iterations": 3},
            {"id": "chair", "role": "synthesis", "system_prompt": "Synthesize the evidence.",
             "tools": ["write_file"], "max_retries": 0, "max_iterations": 3},
        ], "tasks": [
            {"id": "read", "agent_id": "analyst", "prompt_template": "Obtain a current quote."},
            {"id": "combine", "agent_id": "chair", "depends_on": ["read"],
             "input_from": {"report": "read"}, "prompt_template": "Summarize coverage."},
        ],
    }
    (tmp_path / "snapshot_handoff.yaml").write_text(json.dumps(preset))
    seen = []

    class Script:
        def __init__(self, **kwargs):
            self.turn = 0

        def stream_chat(self, messages, **kwargs):
            self.turn += 1
            if "snapshot reader" in messages[0]["content"]:
                if self.turn == 1:
                    return LLMResponse(content="", tool_calls=[ToolCallRequest("quote", "get_ashare_quote", {"code": CODE})])
            else:
                seen.extend(m["content"] for m in messages if m["content"].startswith("## Observed series"))
            return LLMResponse(content="The last trade is available for review. The full trading day has not closed.")

        def close(self):
            pass

    monkeypatch.setattr("src.swarm.worker.ChatLLM", Script)
    result = json.loads(SwarmTool().execute(prompt=f"Analyse {CODE}", preset_name="snapshot_handoff"))
    assert result["status"] == "completed", result
    row, = result["observation_inventory"]
    assert row["field"] == "last_price" and row["frequency"] == "snapshot"
    assert "last_price" in seen[0] and STAMP in seen[0] and "21.86" in seen[0]
