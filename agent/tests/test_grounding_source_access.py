"""The primary source and incidental quotes have separate evidence boundaries."""
from __future__ import annotations

import json

import pytest

from src.agent.grounding import GroundingLedger
from src.agent.loop import AgentLoop
from src.agent.memory import WorkspaceMemory
from src.agent.tools import ToolRegistry
from src.providers.chat import LLMResponse, ToolCallRequest
from src.tools.web_reader_tool import WebReaderTool


URL = "https://example.org/s/article-42?section=updates"
BLOCKED = {"status": "error", "error_code": "verification_required", "error": "Verification required."}
ARTICLE = {"status": "ok", "content": "New distribution contract under review."}
QUOTE = {
    "SAMPLE.US": [{"trade_date": "2026-08-17", "close": 31.25}],
    "_provenance": {"SAMPLE.US": {"source": "yahoo"}},
}


def read(book, payload, url=URL):
    book.ingest_tool_result(tool_name="read_url", arguments={"url": url}, result=json.dumps(payload),
                            call_id="page", success=payload["status"] == "ok")


def test_only_the_requested_link_controls_its_access_state(tmp_path):
    book = GroundingLedger(run_dir=tmp_path, user_message=f"解读[这篇报道]({URL})。")
    read(book, BLOCKED, "https://example.org/s/article-42")
    assert not book.source_limitation()
    read(book, BLOCKED)
    read(book, ARTICLE, "https://example.org/another")
    assert "验证" in book.source_limitation()
    assert "example.org" not in book.source_limitation()
    assert not book.validate_final_answer("我已经读完这篇报道。").valid
    assert book.validate_final_answer("原文需要验证。另一个来源报道了一笔尚未确认的订单。").valid
    read(book, ARTICLE)
    assert not book.source_limitation()
    assert book.validate_final_answer("我已经读完这篇报道。").valid


@pytest.mark.parametrize("prompt", ["这事对 SAMPLE.US 算利好吗？", "¿Es positivo para SAMPLE.US?", "SAMPLE.US — what changed?"])
def test_verified_readonly_repair_uses_the_observation_not_prompt_keywords(tmp_path, prompt):
    book = GroundingLedger(run_dir=tmp_path, user_message=prompt)
    book.ingest_tool_result(tool_name="get_market_data", arguments={"codes": ["SAMPLE.US"]},
                            result=json.dumps(QUOTE), call_id="bars", success=True)
    for _ in range(2):
        assert not book.validate_final_answer("SAMPLE.US (yahoo USD) 收盘价 99999。").valid
    assert "31.25" in book.verified_facts_for_revision()


def test_blocked_page_cannot_fulfil_an_artifact_request(tmp_path):
    book = GroundingLedger(run_dir=tmp_path, user_message=f"请阅读 {URL}并导出报告")
    read(book, BLOCKED)
    book.validate_final_answer("我已阅读了这篇报道。")
    assert not book.verified_facts_for_revision()


def test_article_limit_is_not_a_claim_of_retrieval(tmp_path):
    url = "https://example.net/file/story"
    book = GroundingLedger(run_dir=tmp_path, user_message=f"读一下{url}算利好吗？")
    read(book, BLOCKED, url)
    for false_claim in ["我读完了这篇报道。", "该报道明确披露了新订单。", "I have reviewed the linked article."]:
        assert not book.validate_final_answer(false_claim).valid
    assert "验证" in book.verified_facts_for_revision()
    for assumption in ["如果这篇报道提到新订单，要看具体履约条件。", "等我读完原文，再核对细节。", "我没读到原文。"]:
        assert book.validate_final_answer(assumption).valid


def test_working_source_does_not_let_a_model_invent_prices(tmp_path):
    book = GroundingLedger(run_dir=tmp_path, user_message=f"这件事对公司有帮助吗？ {URL}")
    read(book, ARTICLE)
    for _ in range(2):
        assert not book.validate_final_answer("我读完了这篇报道，收盘价 99999 元。").valid
    assert "已取得" in book.verified_facts_for_revision()
    revised = book.validate_final_answer("仍在评审的意向无法等同于正式签署的合同。", interpretation_only=True)
    assert revised.valid and "99999" not in revised.rendered_answer


@pytest.mark.parametrize("cooperative", [True, False])
def test_url_followup_never_falls_back_to_an_incidental_stock_price(tmp_path, monkeypatch, cooperative):
    tools = ToolRegistry()
    reader = WebReaderTool()
    monkeypatch.setattr(reader, "execute", lambda **kwargs: json.dumps(BLOCKED))
    tools.register(reader)
    visible = []
    prompt = f"读一下这篇报道{URL}。这是利好吗？"
    explanation = "若只是合作意向，仍需看合同是否签署，以及新增业务能否带来实际回款。"
    calls = []

    class Chat:
        def stream_chat(self, messages, on_text_chunk=None, **kwargs):
            calls.append(messages[-1].get("content") or "")
            if len(calls) == 1:
                return LLMResponse(tool_calls=[ToolCallRequest("read", "read_url", {"url": URL})])
            if cooperative and "[REBUILD THE ANSWER]" in calls[-1]:
                draft = explanation
            else:
                draft = "我读完了这篇报道，收盘价 99999 元。"
            on_text_chunk(draft)
            return LLMResponse(content=draft)

        def chat(self, messages, **kwargs):
            return LLMResponse(content="")

    agent = AgentLoop(registry=tools, llm=Chat(), memory=WorkspaceMemory(run_dir=str(tmp_path)),
                      max_iterations=7, event_callback=lambda name, data: visible.append((name, data)))
    result = agent.run(prompt)
    assert result["status"] == "success"
    assert "访问验证" in result["content"] and "截图" in result["content"]
    assert "99999" not in result["content"] and "价格或推导" not in result["content"]
    assert "".join(d["delta"] for e, d in visible if e == "text_delta") == result["content"]
    assert any(e == "tool_result" and d.get("outcome") == "no_data" for e, d in visible)
    assert any("[REBUILD THE ANSWER]" in c for c in calls)
    assert bool(result.get("degraded")) != cooperative
    assert (explanation in result["content"]) == cooperative
