"""Compaction may recover lost readonly results, never replay side effects."""

from __future__ import annotations

import json
from itertools import count
from types import SimpleNamespace

import pytest

from src.agent.context import ContextBuilder
from src.agent.loop import (
    AgentLoop,
    COLLAPSE_TEXT_MIN,
    KEEP_RECENT,
    _STUB_RESULT_CONTENT,
    _context_collapse,
    _fix_tool_pairs,
    _is_cleared,
)
from src.agent.tools import BaseTool, ToolRegistry
from src.agent.trace import TraceWriter


class _Query(BaseTool):
    name = "get_financial_statements"
    repeatable = False
    is_readonly = True

    def __init__(self):
        self.calls = []

    def execute(self, **kwargs):
        self.calls.append(kwargs)
        return json.dumps({"status": "ok", "rows": ["x" * 200]})


@pytest.fixture
def harness(tmp_path):
    tool = _Query()
    registry = ToolRegistry()
    registry.register(tool)
    agent = AgentLoop(
        registry=registry,
        llm=SimpleNamespace(chat=lambda *a, **kw: SimpleNamespace(content="summary")),
    )
    agent.memory.run_dir = str(tmp_path)
    trace = TraceWriter(tmp_path)
    messages = [{"role": "system", "content": "system"}]
    react = []
    call_ids = count()

    def call(arguments, name=None):
        call_id = f"call_{next(call_ids)}"
        name = name or tool.name
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    }
                ],
            }
        )
        agent._process_tool_calls(
            [SimpleNamespace(id=call_id, name=name, arguments=arguments)],
            ContextBuilder,
            messages,
            trace,
            react,
            1,
        )
        return messages[-1]

    def pad(count=KEEP_RECENT):
        for i in range(count):
            call({"padding": i}, name="padding_tool")

    yield SimpleNamespace(
        tool=tool,
        agent=agent,
        trace=trace,
        messages=messages,
        call=call,
        pad=pad,
        run_dir=tmp_path,
    )
    trace.close()


def test_microcompact_reopens_only_lost_argument_variant(harness):
    h = harness
    income = h.call({"statement": "income"})
    balance = h.call({"statement": "balance"})
    h.pad(KEEP_RECENT - 1)

    h.agent._microcompact_and_unblock(h.messages, h.trace, 2)

    assert _is_cleared(income["content"])
    assert not _is_cleared(balance["content"])
    h.call({"statement": "income"})
    assert len(h.tool.calls) == 3, "lost income must execute despite readable balance"
    result = h.call({"statement": "balance"})
    assert json.loads(result["content"])["skipped"] is True
    assert len(h.tool.calls) == 3, "readable balance must remain gated"


def test_variants_clear_separately_and_second_pass_is_idempotent(harness):
    h = harness
    income_args = {"statement": "income", "large": "a" * (COLLAPSE_TEXT_MIN + 1)}
    h.call(income_args)
    income_call = h.messages[1]["tool_calls"][0]
    h.call({"statement": "balance"})
    h.pad(KEEP_RECENT - 1)
    assert h.agent._microcompact_and_unblock(h.messages, h.trace, 2) == [h.tool.name]
    assert h.agent._microcompact_and_unblock(h.messages, h.trace, 3) == []
    h.pad(1)
    assert h.agent._microcompact_and_unblock(h.messages, h.trace, 4) == [h.tool.name]
    assert h.agent._microcompact_and_unblock(h.messages, h.trace, 5) == []

    _context_collapse(h.messages)
    assert income_call["function"]["arguments"] == "{}"
    # Layer 2's lossy arguments must not change the captured identity.
    h.agent._auto_compact(h.messages, h.run_dir, h.trace)
    h.call(income_args)
    h.call({"statement": "balance"})
    assert len(h.tool.calls) == 4
    assert json.loads(h.call(income_args)["content"])["skipped"] is True
    assert len(h.tool.calls) == 4


@pytest.mark.parametrize("compact", ["micro", "auto"])
@pytest.mark.parametrize("duplicate", ["success", "skipped", "error", "stub"])
def test_only_real_readable_duplicate_keeps_lock(
    harness, monkeypatch, compact, duplicate
):
    h = harness
    args = {"statement": "income"}
    original = h.call(args)
    if duplicate != "skipped":
        h.tool.repeatable = True
    if duplicate == "error":
        monkeypatch.setattr(h.tool, "execute", lambda **kw: '{"status":"error"}')
    second = h.call(args)
    h.tool.repeatable = False
    if duplicate == "error":
        monkeypatch.undo()
    if duplicate == "stub":
        h.messages.remove(second)
        _fix_tool_pairs(h.messages)
        second = h.messages[-1]
        assert second["content"] == _STUB_RESULT_CONTENT
    calls_before = len(h.tool.calls)
    if compact == "micro":
        h.pad(KEEP_RECENT - 1)
        h.agent._microcompact_and_unblock(h.messages, h.trace, 2)
        assert _is_cleared(original["content"])
    else:
        h.agent._auto_compact(h.messages, h.run_dir, h.trace)
        assert original not in h.messages
    assert second in h.messages
    result = h.call(args)
    if duplicate == "success":
        assert json.loads(result["content"])["skipped"] is True
        assert len(h.tool.calls) == calls_before
    else:
        assert json.loads(result["content"])["status"] == "ok"
        assert len(h.tool.calls) == calls_before + 1


@pytest.mark.parametrize("compact", ["micro", "auto"])
def test_compaction_never_replays_mutating_tool(harness, compact):
    h = harness
    h.tool.name = "place_order"
    h.tool.is_readonly = False
    h.agent.registry.register(h.tool)
    args = {"symbol": "TEST", "quantity": 1}
    original = h.call(args)
    h.pad()
    if compact == "micro":
        assert h.agent._microcompact_and_unblock(h.messages, h.trace, 2) == []
        assert _is_cleared(original["content"])
    else:
        h.agent._auto_compact(h.messages, h.run_dir, h.trace)
        assert original not in h.messages
    result = h.call(args)
    assert json.loads(result["content"])["skipped"] is True
    assert len(h.tool.calls) == 1, "losing context must never replay an order"


def test_compaction_uses_same_run_dir_identity_as_gate(harness):
    h = harness
    h.call({"statement": "income"})
    h.pad()
    h.agent._microcompact_and_unblock(h.messages, h.trace, 2)
    h.call({"run_dir": ".", "statement": "income"})
    assert len(h.tool.calls) == 2
    result = h.call({"statement": "income", "run_dir": str(h.run_dir)})
    assert json.loads(result["content"])["skipped"] is True
    assert len(h.tool.calls) == 2


def test_none_canonical_key_never_creates_lock(harness, monkeypatch):
    h = harness
    monkeypatch.setattr(h.agent, "_identical_call_key", lambda *args: None)
    h.call({"statement": "income"})
    h.pad()
    h.agent._microcompact_and_unblock(h.messages, h.trace, 2)
    h.agent._auto_compact(h.messages, h.run_dir, h.trace)
    h.call({"statement": "income"})
    h.call({"statement": "income"})
    assert len(h.tool.calls) == 3
    assert not h.agent._called_ok
    assert not h.agent._successful_call_keys


def test_recovered_cached_result_restores_identical_call_gate(harness):
    h = harness
    h.tool.deterministic = True
    args = {"statement": "income"}
    h.call(args)
    h.pad()
    h.agent._microcompact_and_unblock(h.messages, h.trace, 2)
    assert json.loads(h.call(args)["content"])["status"] == "ok"
    assert len(h.tool.calls) == 1, "recovery must use the deterministic cache"
    assert json.loads(h.call(args)["content"]).get("skipped") is True
    assert len(h.tool.calls) == 1


def test_readable_cached_duplicate_keeps_exact_key_locked(harness):
    h = harness
    # A repeatable deterministic tool can have two successful readable copies,
    # including one served by the cache, before the gate becomes applicable.
    h.tool.repeatable = True
    h.tool.deterministic = True
    original = h.call({"statement": "income"})
    cached = h.call({"statement": "income"})
    h.tool.repeatable = False
    h.pad(KEEP_RECENT - 1)

    reopened = h.agent._microcompact_and_unblock(h.messages, h.trace, 2)

    assert _is_cleared(original["content"])
    assert not _is_cleared(cached["content"])
    assert h.tool.name not in reopened
    result = h.call({"statement": "income"})
    assert json.loads(result["content"])["skipped"] is True
    assert len(h.tool.calls) == 1


@pytest.mark.parametrize("degraded", [False, True])
def test_auto_compact_reopens_head_but_preserves_tail_gate(
    harness, monkeypatch, degraded
):
    h = harness
    h.call({"statement": "income"})
    balance = h.call({"statement": "balance"})
    # All messages fit: the real fallback split folds the income pair and
    # retains the balance pair, without mocking the tail selector.
    if degraded:

        def fail_summary(*args, **kwargs):
            raise RuntimeError("offline summary failure")

        monkeypatch.setattr(h.agent.llm, "chat", fail_summary)
    monkeypatch.setattr("src.agent.loop._llm_timeout_seconds", lambda: 1)

    h.agent._auto_compact(h.messages, h.run_dir, h.trace)

    assert balance in h.messages
    if degraded:
        assert "compaction degraded" in h.messages[1]["content"]
    h.call({"statement": "income"})
    assert len(h.tool.calls) == 3, "summary is not readable original income data"
    result = h.call({"statement": "balance"})
    assert json.loads(result["content"])["skipped"] is True
    assert len(h.tool.calls) == 3


class _WorkspaceWrite(BaseTool):
    is_readonly = False

    def __init__(self, path):
        self.name = "revise_input"
        self.path = path

    def execute(self, value, **kwargs):
        self.path.write_text(value)
        return '{"status":"ok"}'


def _file_tools(h, monkeypatch):
    path = h.run_dir / "filing.txt"
    path.write_text("v1")
    writer = _WorkspaceWrite(path)
    h.agent.registry.register(writer)

    def read(**kwargs):
        h.tool.calls.append(kwargs)
        return json.dumps({"value": path.read_text()})

    monkeypatch.setattr(h.tool, "execute", read)
    return path, writer


def _batch(h, names_and_args):
    calls = [SimpleNamespace(id=f"batch_{i}", name=name, arguments=args)
             for i, (name, args) in enumerate(names_and_args)]
    h.messages.append({"role": "assistant", "content": "", "tool_calls": [
        {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}}
        for tc in calls
    ]})
    h.agent._process_tool_calls(calls, ContextBuilder, h.messages, h.trace, [], 1)


@pytest.mark.parametrize("ttl", [0, 300])
def test_same_batch_write_refreshes_duplicate_and_cached_reads(harness, monkeypatch, ttl):
    h = harness
    path, writer = _file_tools(h, monkeypatch)
    h.tool.cache_ttl = ttl
    _batch(h, [(h.tool.name, {}), (writer.name, {"value": "v2"}), (h.tool.name, {})])
    replies = [m for m in h.messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in replies] == ["batch_0", "batch_1", "batch_2"]
    assert [json.loads(m["content"])["value"] for m in (replies[0], replies[2])] == ["v1", "v2"]
    assert path.read_text() == "v2" and len(h.tool.calls) == 2


@pytest.mark.parametrize("stop", ["cancel", "budget"])
def test_write_barrier_respects_stop_during_preceding_read(harness, monkeypatch, stop):
    h = harness
    path, writer = _file_tools(h, monkeypatch)

    def interrupt(**kwargs):
        if stop == "cancel":
            h.agent.cancel()
        else:
            h.agent._budget_stop_reason = "budget exhausted"
        return '{"status":"ok"}'

    monkeypatch.setattr(h.tool, "execute", interrupt)
    _batch(h, [(h.tool.name, {}), (writer.name, {"value": "unwanted"}), (h.tool.name, {"next": True})])
    assert [m["tool_call_id"] for m in h.messages if m["role"] == "tool"] == ["batch_0"]
    assert path.read_text() == "v1"


@pytest.mark.parametrize("compact", ["micro", "auto"])
def test_lost_latest_version_is_restored_by_original_call_id(harness, monkeypatch, compact):
    h = harness
    path, writer = _file_tools(h, monkeypatch)
    tc_args = {"path": path.name}
    v1 = h.call(tc_args)
    h.call({"value": "v2" * 120}, name=writer.name)
    v2 = h.call(tc_args)
    content_v2 = v2["content"]
    h.pad()
    if compact == "micro":
        h.agent._microcompact_and_unblock(h.messages, h.trace, 3)
        old = json.loads(v1["content"])
        assert old["value"] == "v1"
        assert old["_superseded_by_compacted_call_id"] == v2["tool_call_id"]
        assert _is_cleared(v2["content"])
    else:
        h.agent._auto_compact(h.messages, h.run_dir, h.trace, tail_token_budget=20)
        assert v2 not in h.messages
        saved = next(h.run_dir.glob("transcript_*.jsonl"))
        assert any(json.loads(line).get("content") == content_v2 for line in saved.read_text().splitlines())

    # The source can change outside the Agent; a historical receipt must
    # carry its original content and provenance rather than claiming a refetch.
    path.write_text("later external version")
    latest = h.call(tc_args)
    payload = json.loads(latest["content"])
    assert payload.pop("_restored_from_call_id") == v2["tool_call_id"]
    assert payload == json.loads(content_v2)
    assert len(h.tool.calls) == 2
    events = list(TraceWriter.read(h.run_dir))
    replay = next(row for row in events if row["type"] == "tool_result_replayed")
    assert (replay["source_call_id"], replay["call_id"]) == (v2["tool_call_id"], latest["tool_call_id"])
    assert json.loads(h.call(tc_args)["content"])["skipped"]


def test_a_later_write_expires_pending_replay_but_a_note_and_a_failed_write_do_not(harness, monkeypatch):
    from src.tools.remember_tool import RememberTool

    h = harness
    path, writer = _file_tools(h, monkeypatch)
    tc_args = {"path": path.name}
    h.call(tc_args)
    h.call({"value": "v2" * 120}, name=writer.name)
    v2 = h.call(tc_args)["content"]
    h.pad()
    h.agent._microcompact_and_unblock(h.messages, h.trace, 3)

    h.agent.registry.register(RememberTool(memory=SimpleNamespace()))
    monkeypatch.setattr(h.agent.registry.get("remember"), "execute", lambda **kwargs: '{"status":"ok"}')
    h.call({"action": "save", "content": "prefers concise answers"}, name="remember")
    with monkeypatch.context() as patch:
        patch.setattr(writer, "execute", lambda **kwargs: '{"status":"error"}')
        h.call({"value": "unwritten"}, name=writer.name)
    assert json.loads(h.call(tc_args)["content"])["value"] == json.loads(v2)["value"]
    assert len(h.tool.calls) == 2

    h.pad()
    h.agent._microcompact_and_unblock(h.messages, h.trace, 4)
    h.call({"value": "v3"}, name=writer.name)
    assert json.loads(h.call(tc_args)["content"])["value"] == "v3"
    assert len(h.tool.calls) == 3


@pytest.mark.parametrize("freshness", ["ttl_expired", "no_cache"])
def test_expired_or_explicitly_fresh_read_is_not_restored(harness, monkeypatch, freshness):
    h = harness
    path, writer = _file_tools(h, monkeypatch)
    args = {"path": path.name}
    if freshness == "ttl_expired":
        h.tool.cache_ttl = 300
    else:
        args["no_cache"] = True

    h.call(args)
    h.call({"value": "v2" * 100}, name=writer.name)
    h.call(args)
    h.pad()
    h.agent._microcompact_and_unblock(h.messages, h.trace, 3)
    path.write_text("v3")
    if freshness == "ttl_expired":
        h.agent._identical_cached_at[h.agent._identical_call_key(h.tool.name, args)] = 0
    reply = json.loads(h.call(args)["content"])
    assert reply == {"value": "v3"}
    assert len(h.tool.calls) == 3


def test_a_successful_mutating_tool_is_never_served_from_a_cache(harness, monkeypatch):
    h = harness
    _, writer = _file_tools(h, monkeypatch)
    writer.cache_ttl = 300
    writer.repeatable = True
    calls = []

    def run(**kwargs):
        calls.append(kwargs)
        return json.dumps({"number": len(calls)})

    monkeypatch.setattr(writer, "execute", run)
    assert json.loads(h.call({"value": "ok"}, name=writer.name)["content"])["number"] == 1
    assert json.loads(h.call({"value": "ok"}, name=writer.name)["content"])["number"] == 2
