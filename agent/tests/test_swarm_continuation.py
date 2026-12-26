"""Continue saved research without replaying tools or hiding partial delivery."""

from __future__ import annotations

import json
import threading
import time

from src.providers.chat import LLMResponse, ProviderStreamError, ToolCallRequest
from src.swarm import checkpoint
from src.swarm.models import SwarmAgentSpec, SwarmTask
from src.swarm.worker import _run_worker_impl, agent_artifact_dir


class Registry:
    def __init__(self):
        self.calls = 0

    def get_definitions(self):
        return []

    def get(self, name):
        return None

    def execute(self, name, arguments):
        self.calls += 1
        return json.dumps({"status": "ok", "revenue_usd": 26000000000})


class Provider:
    def __init__(self, steps):
        self.steps = iter(steps)
        self.seen = []

    def stream_chat(self, messages, **kwargs):
        self.seen.append(json.loads(json.dumps(messages)))
        step = next(self.steps)
        if callable(step):
            return step(kwargs)
        return step


def run(tmp_path, registry, monkeypatch, provider, **kwargs):
    monkeypatch.setattr("src.swarm.worker.build_swarm_registry", lambda *a, **k: registry)
    return _run_worker_impl(
        SwarmAgentSpec(id="analyst", role="Analyst", system_prompt="Research", max_iterations=4),
        SwarmTask(id="task", agent_id="analyst", prompt_template="Analyze NVDA"),
        {},
        {},
        tmp_path,
        llm=provider,
        **kwargs,
    )


def fail_stream(kwargs):
    kwargs["on_text_chunk"]("Revenue $26B; remaining risk work")
    raise RuntimeError("provider disconnected")


def test_retry_preserves_real_tool_result_and_partial_stream(tmp_path, monkeypatch):
    registry = Registry()
    first = Provider(
        [
            LLMResponse(
                content="Reading filing",
                tool_calls=[ToolCallRequest(id="filing", name="probe", arguments={})],
                finish_reason="tool_calls",
            ),
            fail_stream,
        ]
    )
    interrupted = run(tmp_path, registry, monkeypatch, first)
    assert interrupted.status == "failed"
    assert interrupted.summary == "Revenue $26B; remaining risk work"
    assert registry.calls == 1
    artifact = agent_artifact_dir(tmp_path, "analyst")
    assert (artifact / "messages.json").is_file()
    # Old tool-written deliverables must not replace the resumed conclusion.
    (artifact / "report.md").write_text("Old preliminary view")
    second = Provider([LLMResponse(content="Hold. Revenue $26B; risk still uncertain.", finish_reason="stop")])
    completed = run(tmp_path, registry, monkeypatch, second, resume=True)
    assert completed.status == "completed"
    assert completed.summary == "Hold. Revenue $26B; risk still uncertain."
    assert registry.calls == 1
    messages = second.seen[0]
    assert any(m.get("role") == "tool" and "26000000000" in m["content"] for m in messages)
    assert any(m.get("content") == interrupted.summary for m in messages)
    assert messages[-1]["role"] == "user"


def test_cancelled_stream_is_saved_without_dispatching_tools(tmp_path, monkeypatch):
    registry = Registry()
    cancel = threading.Event()

    def cancelled(kwargs):
        kwargs["on_text_chunk"]("Available evidence: $26B")
        cancel.set()
        return LLMResponse(
            content="Available evidence: $26B", tool_calls=[ToolCallRequest(id="never", name="probe", arguments={})]
        )

    result = run(tmp_path, registry, monkeypatch, Provider([cancelled]), cancel_event=cancel)
    assert result.status == "cancelled"
    assert result.summary == "Available evidence: $26B"
    assert registry.calls == 0
    data = json.loads(checkpoint.path_for(tmp_path, "task").read_text())
    assert data["last_content"] == result.summary


def test_failed_stream_retry_without_new_tokens_preserves_partial(tmp_path, monkeypatch):
    registry = Registry()
    def disconnect(kwargs):
        kwargs["on_text_chunk"]("Partial analysis before connection reset.")
        raise ProviderStreamError(provider="test", model="test", original=ConnectionResetError())
    def silent_failure(kwargs):
        raise RuntimeError("retry disconnected before generating text")
    monkeypatch.setattr("src.swarm.worker._escalated_stream_retry_delay_s", lambda _: 0)
    result = run(tmp_path, registry, monkeypatch, Provider([disconnect, silent_failure]))
    assert result.status == "failed"
    assert result.summary == "Partial analysis before connection reset."


def test_unknown_tool_outcome_is_disclosed_not_replayed(tmp_path):
    initial = [
        {"role": "system", "content": "research\n## Current Date & Time\nold"},
        {"role": "user", "content": "task"},
    ]
    key = checkpoint.context_key(initial, [], "model")
    messages = initial + [
        {
            "role": "assistant",
            "content": "Saving report",
            "tool_calls": [{"id": "pending", "function": {"name": "write_file", "arguments": "{}"}}],
        }
    ]
    checkpoint.save(tmp_path, "task", key=key, messages=messages, last_content="Saving report", data_tool_calls=0, loaded_tools=[])
    next_run = tmp_path / "next"
    next_run.mkdir()
    assert checkpoint.transfer(tmp_path, next_run, "task")
    fresh = {"role": "system", "content": "research\n## Current Date & Time\nnew"}
    restored, _, _, _ = checkpoint.restore(next_run, "task", key=key, system=fresh)
    assert restored[0] == fresh
    outcomes = [m for m in restored if m.get("tool_call_id") == "pending"]
    assert len(outcomes) == 1
    assert json.loads(outcomes[0]["content"])["error_code"] == "interrupted_tool_result"
    assert checkpoint.restore(tmp_path, "task", key="different instructions", system=fresh) is None


def test_empty_resumed_response_does_not_pass_using_old_report(tmp_path, monkeypatch):
    registry = Registry()
    run(tmp_path, registry, monkeypatch, Provider([fail_stream]))
    artifact = agent_artifact_dir(tmp_path, "analyst")
    (artifact / "report.md").write_text("Prior partial analysis")
    result = run(
        tmp_path, registry, monkeypatch, Provider([LLMResponse(content="", finish_reason="stop")]), resume=True
    )
    assert result.status == "incomplete"
    assert "empty deliverable" in result.error
    assert result.summary == "Prior partial analysis"


def test_iteration_limit_does_not_certify_an_old_report(tmp_path, monkeypatch):
    registry = Registry()
    run(tmp_path, registry, monkeypatch, Provider([fail_stream]))
    (agent_artifact_dir(tmp_path, "analyst") / "report.md").write_text("Prior research still needs review")
    # Consume the turn budget without producing a new deliverable. A tool
    # failure or content filter cannot promote the previous report to final.
    steps = [LLMResponse(content_filter_triggered=True)]
    steps.extend(LLMResponse(tool_calls=[ToolCallRequest(f"probe-{i}", "probe", {})]) for i in range(3))
    result = run(tmp_path, registry, monkeypatch, Provider(steps), resume=True)
    assert result.status == "incomplete"
    assert result.summary == "Prior research still needs review"


def test_new_run_continues_failed_task_without_repeating_completed_role_or_tools(tmp_path, monkeypatch):
    from src.swarm.runtime import SwarmRuntime
    from src.swarm.store import SwarmStore

    monkeypatch.setattr("src.swarm.presets.USER_PRESETS_DIR", tmp_path)
    (tmp_path / "continue_check.yaml").write_text(json.dumps({
        "name": "continue_check",
        "agents": [{"id": "analyst", "role": "Researcher", "system_prompt": "Summarize the evidence.",
                    "max_retries": 0, "max_iterations": 4}],
        "tasks": [{"id": "first", "agent_id": "analyst", "prompt_template": "Read the filing."},
                  {"id": "second", "agent_id": "analyst", "prompt_template": "Review the filing.",
                   "depends_on": ["first"], "input_from": {"filing": "first"}}],
    }), encoding="utf-8")
    registry = Registry()
    providers = [
        Provider([LLMResponse(content="The first task delivered a complete filing summary.")]),
        Provider([LLMResponse(tool_calls=[ToolCallRequest("quote", "probe", {})]), fail_stream]),
        Provider([LLMResponse(content="The final review incorporates the recorded filing and its risks.")]),
    ]
    instances = iter(providers)
    for provider in providers:
        provider.close = lambda: None
    monkeypatch.setattr("src.swarm.worker.ChatLLM", lambda **kw: next(instances))
    monkeypatch.setattr("src.swarm.worker.build_swarm_registry", lambda *a, **kw: registry)
    snapshots = []
    monkeypatch.setattr(SwarmRuntime, "_prefetch_grounding_data", lambda self, run: snapshots.append(run.id))
    store = SwarmStore(base_dir=tmp_path / "runs")
    runtime = SwarmRuntime(store)

    def terminal(run):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            latest = store.load_run(run.id)
            if latest.status in ("failed", "completed", "cancelled"):
                return latest
            time.sleep(0.02)
        raise AssertionError("test swarm did not terminate")

    first = terminal(runtime.start_run("continue_check", {"target": "same subject"}))
    assert first.status == "failed" and [task.status for task in first.tasks] == ["completed", "failed"]
    resumed = terminal(runtime.start_run("continue_check", first.user_vars, resume_from=first))
    assert resumed.status == "completed" and "final review" in resumed.final_report
    assert registry.calls == 1 and snapshots == [first.id]
    history = providers[2].seen[0]
    assert any(m.get("tool_call_id") == "quote" and "26000000000" in m["content"] for m in history)
    assert any("remaining risk work" in (m.get("content") or "") for m in history)
    assert [len(p.seen) for p in providers] == [1, 2, 1]
    assert (store.run_dir(resumed.id) / "artifacts/analyst/first/summary.md").is_file()
    assert (store.run_dir(resumed.id) / "artifacts/analyst/second/summary.md").is_file()


def test_explicit_continuation_copies_checkpoint_and_keeps_completed_input(tmp_path):
    from src.swarm.models import RunStatus, SwarmRun, TaskStatus
    from src.swarm.runtime import SwarmRuntime
    from src.swarm.store import SwarmStore
    from src.swarm.task_store import TaskStore

    store = SwarmStore(base_dir=tmp_path)
    agents = [SwarmAgentSpec(id=x, role=x, system_prompt="research") for x in ("a", "b")]
    tasks = [
        SwarmTask(id="a", agent_id="a", prompt_template="research"),
        SwarmTask(id="b", agent_id="b", prompt_template="synthesize", depends_on=["a"], input_from={"input": "a"}),
    ]
    prior = SwarmRun(
        id="old",
        preset_name="demo",
        agents=agents,
        tasks=tasks,
        user_vars={"target": "NVDA"},
        created_at="2026-11-13T00:00:00Z",
        status=RunStatus.failed,
    )
    store.create_run(prior)
    previous = TaskStore(store.run_dir(prior.id))
    for task in tasks:
        previous.save_task(task)
    previous.update_status("a", TaskStatus.completed, summary="Revenue $26B")
    previous.update_status("b", TaskStatus.failed, summary="Risk work in progress")
    artifact = agent_artifact_dir(store.run_dir(prior.id), "b")
    artifact.mkdir(parents=True)
    system = {"role": "system", "content": "research"}
    initial = [system, {"role": "user", "content": "finish the review"}]
    checkpoint.save(store.run_dir(prior.id), "b", key="prior", messages=initial,
                    last_content="partial", data_tool_calls=0, loaded_tools=[])
    (artifact / "report.md").write_text("Prior partial work")
    resumed = prior.model_copy(update={"id": "next", "status": RunStatus.pending})
    store.create_run(resumed)
    current = TaskStore(store.run_dir(resumed.id))
    for task in tasks:
        current.save_task(task)
    summaries = {}
    SwarmRuntime(store)._apply_resume_overlay(resumed, store.run_dir(resumed.id), current, prior, summaries)
    assert summaries == {"a": "Revenue $26B"}
    assert current.load_task("b").status == TaskStatus.pending
    copied = agent_artifact_dir(store.run_dir(resumed.id), "b")
    messages, partial, count, _ = checkpoint.restore(store.run_dir(resumed.id), "b", "prior", system)
    assert partial == "partial" and count == 0 and messages[0] == system
    assert (copied / "report.md").read_text() == "Prior partial work"
    # Different questions must not inherit prior securities' completed research.
    changed = resumed.model_copy(update={"id": "different", "user_vars": {"target": "JPM"}})
    store.create_run(changed)
    current = TaskStore(store.run_dir(changed.id))
    for task in tasks:
        current.save_task(task)
    kept = {}
    SwarmRuntime(store)._apply_resume_overlay(changed, store.run_dir(changed.id), current, prior, kept)
    assert not kept
    assert not checkpoint.exists(store.run_dir(changed.id), "b")
