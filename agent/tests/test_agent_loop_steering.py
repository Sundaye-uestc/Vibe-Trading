"""The foreground loop alone may take user input and schedule new work."""

from __future__ import annotations

import copy
import json
import queue
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import src.agent.loop as kernel
from src.agent.context import ContextBuilder
from src.agent.loop import AgentLoop
from src.agent.memory import WorkspaceMemory
from src.agent.progress import emit_progress
from src.agent.recovery_evidence import PriorToolObservation
from src.agent.tools import BaseTool, ToolRegistry
from src.agent.trace import TraceWriter
from src.providers.chat import LLMResponse, ToolCallRequest


class _Tool(BaseTool):
    def __init__(self, name, execute, *, readonly=True):
        self.name = name
        self.is_readonly = readonly
        self.action = Mock(side_effect=execute)
        self.cache_ttl = 300 if readonly else 0

    def execute(self, **kwargs):
        return self.action(**kwargs)


def _calls(*tools):
    return LLMResponse(tool_calls=[ToolCallRequest(str(i), tool, {}) for i, tool in enumerate(tools)])


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(kernel, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(kernel, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setitem(vars(kernel), "STALL_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(
        ContextBuilder, "build_messages",
        lambda self, text, history=None: [{"role": "system", "content": "Help."}, *(history or []),
                                         {"role": "user", "content": text}],
    )

    def factory(*responses, tools=(), iterations=6):
        registry = ToolRegistry()
        for tool in tools:
            registry.register(tool)
        state = SimpleNamespace(requests=[], definitions=[], pending=[], events=[])
        replies = iter(responses)

        def request(messages, tools, **kwargs):
            state.requests.append(copy.deepcopy(messages))
            state.definitions.append(tools)
            item = next(replies)
            return item(**kwargs) if callable(item) else item

        def take():
            items, state.pending = state.pending, []
            return items

        run_dir = tmp_path / "run"
        run_dir.mkdir(exist_ok=True)
        state.agent = AgentLoop(
            registry, SimpleNamespace(model_name="offline", stream_chat=request),
            memory=WorkspaceMemory(run_dir=str(run_dir)), max_iterations=iterations,
            event_callback=lambda kind, payload: state.events.append((kind, payload)),
        )
        state.run_dir = run_dir
        state.agent.take_pending_inputs = take
        return state

    return factory


def test_mid_read_delivers_fifo_corrections_once_and_extends_the_identity_ledger(make):
    def read(**kwargs):
        h.pending.extend([
            {"role": "user", "content": "也查看 AAPL.US"},
            {"role": "user", "content": "按行业比较"},
        ])
        return '{"ok":true}'

    h = make(_calls("inspect"), LLMResponse(content="好的。"), tools=[_Tool("inspect", read)])
    assert h.agent.run("先检查条件")["status"] == "success"
    assert len(h.requests) == 2
    assert [m["content"] for m in h.requests[1][-2:]] == ["也查看 AAPL.US", "按行业比较"]
    assert h.requests[1][-3]["role"] == "tool"
    assert h.agent._grounding.authorized_symbols == {"AAPL.US"}
    assert not h.agent._grounding._evidence
    assert not h.pending
    trace = TraceWriter.read(h.run_dir)
    assert [m["content"] for m in trace if m.get("queued")] == ["也查看 AAPL.US", "按行业比较"]


def test_steering_before_first_request_and_during_planning_drops_stale_calls(make):
    def plan(on_text_chunk, **kwargs):
        on_text_chunk("stale plan")
        h.pending.append({"role": "user", "content": "Do not write anything"})
        return _calls("write")

    write = _Tool("write", lambda **kwargs: "{}", readonly=False)
    h = make(plan, LLMResponse(content="Understood."), tools=[write])
    h.pending.append({"role": "user", "content": "first", "tool_calls": [{"id": "injected"}]})
    result = h.agent.run("Do this")
    assert result["status"] == "success"
    assert h.requests[0][-1] == {"role": "user", "content": "first"}
    assert h.requests[1][-1]["content"] == "Do not write anything"
    assert not any(m.get("tool_calls") for m in h.requests[1])
    write.action.assert_not_called()
    assert any(event == "stream_reset" for event, _ in h.events)


def test_interrupt_between_batches_keeps_pairs_and_suppresses_later_writes(make):
    def read(**kwargs):
        h.pending.append({"role": "user", "content": "Just summarize"})
        return '{"status":"ok"}'

    write = _Tool("write", lambda **kwargs: "{}", readonly=False)
    h = make(_calls("inspect", "write", "write"), LLMResponse(content="Summary."),
             tools=[_Tool("inspect", read), write])
    assert h.agent.run("Read and write")["status"] == "success"
    write.action.assert_not_called()
    assert h.requests[1][-1]["content"] == "Just summarize"
    results = [m for m in h.requests[1] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == ["0", "1", "2"]
    assert all(json.loads(m["content"])["skipped"] for m in results[1:])


def test_steering_retains_existing_url_access_failure_and_tracks_new_link(make):
    h = make(LLMResponse(content="请贴出正文。"))
    h.pending.append({"role": "user", "content": "请读 https://example.org/news"})
    h.agent.run("你好")
    ledger = h.agent._grounding
    ledger.ingest_tool_result(
        tool_name="read_url", arguments={"url": "https://example.org/news"},
        result='{"error_code":"verification_required"}', call_id="read", success=False,
    )
    ledger.add_user_input("请简短些", [])
    assert "访问验证" in ledger.source_limitation()


def test_input_during_final_prose_stays_for_next_turn(make):
    def done(on_text_chunk, **kwargs):
        on_text_chunk("Done.")
        h.pending.append({"role": "user", "content": "Next"})
        return LLMResponse(content="Done.")

    h = make(done)
    assert h.agent.run("Hello")["content"] == "Done."
    assert [m["content"] for m in h.pending] == ["Next"]


def test_cancel_before_queued_delivery_leaves_message_pending(make):
    def stop(**kwargs):
        h.pending.append({"role": "user", "content": "later"})
        h.agent.cancel()
        return "{}"

    h = make(_calls("inspect"), tools=[_Tool("inspect", stop)])
    assert h.agent.run("Hello")["status"] == "cancelled"
    assert len(h.pending) == 1


def _receipt(name="inspect"):
    return json.dumps({"status": "background", "task_id": "one", "tool": name, "message": "Running"})


def test_background_handoff_does_not_cache_or_grant_evidence_and_suppresses_late_progress(make):
    ready, finished, release = threading.Event(), threading.Event(), threading.Event()

    def read(**kwargs):
        ready.set()
        release.wait(5)
        emit_progress(stage="late-progress")
        finished.set()
        return '{"price": 12}'

    def wait(name, args, call_id, result_queue, timeout, cancelled):
        assert ready.wait(2)
        h.pending.append({"role": "user", "content": "Use the other period"})
        return _receipt(), None

    read_tool = _Tool("inspect", read)
    h = make(_calls("inspect"), _calls("inspect"), LLMResponse(content="Running."), tools=[read_tool])
    host = Mock()
    host.eligible.return_value = True
    host.running_receipt.side_effect = [None, _receipt()]
    host.wait.side_effect = wait
    h.agent.background_turn = host
    try:
        result = h.agent.run("Look up")
        assert result["status"] == "success"
        assert h.requests[1][-1]["content"] == "Use the other period"
        assert host.running_receipt.call_count == 2
        host.wait.assert_called_once()
        read_tool.action.assert_called_once()
        assert not h.agent._called_identical and not h.agent._called_ok
        assert not h.agent._grounding._evidence and not h.agent._grounding._tool_failures
        for event, data in h.events:
            if event == "tool_result":
                assert data["status"] == "ok" and data["background_task_id"] == "one"
        trace = TraceWriter.read(h.run_dir)
        assert [e["status"] for e in trace if e["type"] == "tool_result"] == ["background", "background"]
    finally:
        release.set()
        assert finished.wait(2)
    assert not any(data.get("stage") == "late-progress" for _, data in h.events)


def test_write_tool_stays_synchronous_and_backtest_receipt_is_not_a_result(make, monkeypatch):
    archive = Mock()
    monkeypatch.setattr(kernel, "_archive_backtest_result", archive)
    backtest = _Tool("backtest", lambda **kw: _receipt("backtest"), readonly=False)
    h = make(_calls("backtest"), LLMResponse(content="Running."), tools=[backtest])
    host = Mock()
    h.agent.background_turn = host
    h.agent.run("Check AAPL.US")
    backtest.action.assert_called_once()
    host.eligible.assert_not_called()
    archive.assert_not_called()
    assert not h.agent._called_ok


@pytest.mark.parametrize("configured", [True, False])
def test_session_shell_uses_only_its_own_manager_even_with_lazy_registry(make, monkeypatch, configured):
    global_manager = Mock(side_effect=AssertionError("global queue should not be read"))
    monkeypatch.setattr(kernel, "get_background_manager", global_manager)
    tools = [_Tool(f"read{i}", lambda **kw: "{}") for i in range(24)]
    h = make(LLMResponse(content="Reviewed."), tools=tools)
    registry = getattr(h.agent.registry, "source", h.agent.registry)
    manager = Mock()
    manager.drain_notifications.return_value = [{"task_id": "t", "status": "done", "result": "own result"}]
    registry.background = manager if configured else None
    assert h.agent.run("hello", session_id="mine")["status"] == "success"
    global_manager.assert_not_called()
    assert ("own result" in str(h.requests[0])) is configured


def test_wait_timeout_keeps_the_existing_error_contract(make):
    h = make(_calls("inspect"), LLMResponse(content="Timeout."), tools=[_Tool("inspect", lambda **kw: "{}")])
    host = Mock()
    host.eligible.return_value = True
    host.running_receipt.return_value = None
    host.wait.side_effect = queue.Empty
    h.agent.background_turn = host
    assert h.agent.run("Check")["status"] == "success"
    assert json.loads(h.requests[1][-1]["content"])["error_code"] == "tool_timeout"


def _observation(code, success=True):
    return PriorToolObservation(
        tool="get_market_data", arguments={"codes": [code]},
        result=json.dumps({code: [{"trade_date": "2026-12-20", "close": 123}],
                           "_provenance": {code: {"source": "yahoo"}}}),
        call_id=f"old-{code}", success=success, observed_at="2026-12-20", attempt_id="source",
    )


def test_wake_observations_do_not_grant_new_identities_or_accept_prose(make, monkeypatch):
    monkeypatch.setattr(kernel, "get_current_goal_context", Mock(side_effect=AssertionError("goal")))
    h = make(LLMResponse(content="Received."))
    h.agent.background_wake = True
    h.agent.background_observations = (_observation("AAPL.US"), _observation("OTHER.US"),
                                       _observation("MSFT.US", False), {"tool": "search_symbol"})
    h.pending.append({"role": "user", "content": "New request"})
    result = h.agent.run("Review AAPL.US", session_id="mine")
    assert result["status"] == "success"
    assert h.definitions == [None]
    assert len(h.pending) == 1
    ledger = h.agent._grounding
    assert ledger.authorized_symbols == {"AAPL.US"}
    assert ledger._session_symbols == {"AAPL.US"}
    assert [(item.symbol, item.value) for item in ledger._evidence] == [("AAPL.US", 123)]
    assert [item["call_id"] for item in ledger._tool_failures] == ["old-MSFT.US"]


def test_background_wake_cannot_run_tools_even_if_model_ignores_text_only(make):
    tool = _Tool("write", lambda **kw: "{}", readonly=False)
    h = make(_calls("write"), tools=[tool])
    h.agent.background_wake = True
    h.agent.background_observations = (_observation("AAPL.US"),)
    assert h.agent.run("Review AAPL.US")["status"] == "failed"
    assert h.definitions == [None]
    tool.action.assert_not_called()


def test_wake_without_results_fails_closed(make):
    h = make()
    h.agent.background_wake = True
    assert h.agent.run("Empty report")["status"] == "failed"
    assert not h.requests


def test_empty_background_reply_is_not_a_new_research_turn(make):
    h = make(LLMResponse(content="  "), _calls("write"))
    h.agent.background_wake = True
    h.agent.background_observations = (_observation("AAPL.US"),)
    assert h.agent.run("Review AAPL.US")["status"] == "failed"
    assert len(h.requests) == 1


def test_detached_backtest_only_uses_its_own_completed_metrics(make):
    h = make(LLMResponse(content="Complete."))
    h.agent.background_wake = True
    metrics = h.run_dir / "metrics.json"
    metrics.write_text('{"max_drawdown": -0.99}')
    h.agent.background_observations = (PriorToolObservation(
        tool="backtest", arguments={"run_dir": "/other"},
        result=json.dumps({"status": "ok", "summary": {"codes": ["OTHER.US"], "metrics": {"max_drawdown": -0.2}}}),
        call_id="bg-test", success=True, observed_at="2026-12-20", attempt_id="source",
    ),)
    assert h.agent.run("Summarize the report.")["status"] == "success"
    ledger = h.agent._grounding
    assert not ledger.authorized_symbols and "OTHER.US" not in ledger._session_symbols
    assert [item["value"] for item in ledger._analysis_metrics] == [-0.2]


def test_real_handoff_is_collected_after_the_foreground_turn_returns(make, tmp_path, monkeypatch):
    from src.session.background import SessionBackground, TurnBackground, observations
    from src.session.models import Session
    from src.session.store import SessionStore

    events = queue.Queue()
    store = SessionStore(tmp_path / "sessions")
    session = store.create_session(Session())
    box = SessionBackground(store, session.session_id, lambda: events.put(True))
    steering, release = threading.Event(), threading.Event()
    handoff = TurnBackground(box, "initial", threading.Event(), steering)
    handoff.delay = 30
    monkeypatch.setattr(_Tool, "background_safe", True, raising=False)

    def read(**kwargs):
        h.pending.append({"role": "user", "content": "Summarize later"})
        steering.set()
        assert release.wait(5)
        return json.dumps({"status": "ok", "value": 123})

    tool = _Tool("inspect", read)
    h = make(_calls("inspect"), LLMResponse(content="Continuing in the background."), tools=[tool])
    h.agent.background_turn = handoff
    try:
        assert h.agent.run("Inspect")["status"] == "success"
        assert h.requests[1][-1]["content"] == "Summarize later"
        assert "123" not in h.requests[1][-2]["content"]
        assert box.public_items()[0]["status"] == "running"
        assert events.get(timeout=2)
    finally:
        release.set()
    assert events.get(timeout=2)
    rows = box.completed()
    assert [row["status"] for row in rows] == ["ready"]
    (result,) = observations(rows)
    assert result.success and json.loads(result.result)["value"] == 123
    tool.action.assert_called_once()


def test_forced_last_answer_cannot_dispatch_unreviewable_action(make):
    write = _Tool("write", lambda **kwargs: "{}", readonly=False)
    h = make(_calls("write"), tools=[write], iterations=1)
    assert h.agent.run("Do this")["status"] == "failed"
    assert h.definitions == [None]
    write.action.assert_not_called()


def test_inputs_arriving_during_compaction_are_applied_before_request(make, monkeypatch):
    h = make(LLMResponse(content="Okay."))
    sizes = []

    def compact(messages, *args):
        sizes.append(len(messages))
        if len(sizes) == 1:
            h.pending.append({"role": "user", "content": "Focus on AAPL.US"})

    monkeypatch.setattr(h.agent, "_compact_to_budget", compact)
    assert h.agent.run("Initial")["status"] == "success"
    assert h.requests[0][-1] == {"role": "user", "content": "Focus on AAPL.US"}
    assert sizes == [2, 3]
