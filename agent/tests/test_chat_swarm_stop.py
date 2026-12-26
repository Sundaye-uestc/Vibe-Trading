"""A web chat stop reaches the exact runtime running its committee."""

import asyncio
from datetime import datetime, timezone
import json
import threading
import time
from uuid import uuid4

import httpx
import pytest

import api_server
from src.providers.chat import LLMResponse, ToolCallRequest
from src.session.events import EventBus
from src.session.service import SessionService
from src.session.store import SessionStore
from src.swarm import runtime as rt
from src.swarm.models import RunStatus, SwarmAgentSpec, SwarmRun, SwarmTask, WorkerResult
from src.swarm.store import SwarmStore
from src.tools.swarm_tool import SwarmTool


@pytest.fixture
def chat(tmp_path, monkeypatch):
    store = SwarmStore(tmp_path / "swarms")
    service = SessionService(SessionStore(tmp_path / "sessions"), EventBus(), tmp_path / "runs")
    monkeypatch.setattr(api_server, "_get_session_service", lambda: service)
    monkeypatch.setattr("src.swarm.store.swarm_runs_root", lambda: store.base_dir)
    monkeypatch.setattr("src.config.load_swarm_agent_config", lambda: None)
    monkeypatch.setattr("src.config.loader.load_runtime_agent_config", lambda **kw: None)
    monkeypatch.setattr("src.tools._discover_subclasses", lambda: [SwarmTool])
    monkeypatch.setattr(rt, "_ensure_dotenv", lambda: None)
    monkeypatch.setattr(rt.SwarmRuntime, "_prefetch_grounding_data", lambda *_: None)
    monkeypatch.setattr(rt, "build_run_from_preset", _one_worker)
    return service, store


def _one_worker(preset, variables):
    return SwarmRun(
        id=uuid4().hex, preset_name=preset, user_vars=variables,
        created_at=datetime.now(timezone.utc).isoformat(),
        agents=[SwarmAgentSpec(id="analyst", role="Analyst", system_prompt="Review", timeout_seconds=15)],
        tasks=[SwarmTask(id="review", agent_id="analyst", prompt_template="Review")],
    )


class _Chair:
    def stream_chat(self, messages, **kwargs):
        return LLMResponse(tool_calls=[ToolCallRequest("committee", "run_swarm", {"prompt": "review"})])


async def _wait_terminal(store, run_id):
    for _ in range(200):
        run = store.load_run(run_id)
        if run and run.status in (RunStatus.cancelled, RunStatus.completed, RunStatus.failed):
            return run
        await asyncio.sleep(.01)
    pytest.fail(f"swarm {run_id} did not terminate")


@pytest.mark.parametrize("before_registration", [False, True])
def test_stop_from_chat_route_reaches_running_or_late_starting_swarm(chat, monkeypatch, before_registration):
    service, store = chat
    reached = threading.Event()
    release = threading.Event()
    ran_worker = threading.Event()
    monkeypatch.setattr("src.providers.chat.ChatLLM", _Chair)
    # A stopped chat should wake without waiting for the next poll.
    monkeypatch.setattr("src.tools.swarm_tool._POLL_INTERVAL_SECONDS", 30)

    def build(preset, variables):
        if before_registration:
            reached.set()
            assert release.wait(8)
        return _one_worker(preset, variables)

    def worker(*args, cancel_event, **kwargs):
        ran_worker.set()
        reached.set()
        assert cancel_event.wait(8)
        return WorkerResult(status="cancelled", summary="")

    monkeypatch.setattr(rt, "build_run_from_preset", build)
    monkeypatch.setattr(rt, "run_worker", worker)

    async def exercise():
        sid = service.create_session().session_id
        transport = httpx.ASGITransport(app=api_server.app, client=("127.0.0.1", 52221))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            sent = await client.post(f"/sessions/{sid}/messages", json={"content": "Review the situation"})
            assert sent.status_code == 200, sent.text
            attempt_id = sent.json()["attempt_id"]
            task = service._active_tasks[sid]
            try:
                assert await asyncio.to_thread(reached.wait, 8)
                stale = await client.post(f"/sessions/{sid}/cancel", params={"expected_attempt_id": "older"})
                assert stale.json()["status"] == "attempt_changed"
                stopped = await client.post(f"/sessions/{sid}/cancel", params={"expected_attempt_id": attempt_id})
                assert stopped.json()["status"] == "cancelled"
            finally:
                release.set()
            await asyncio.wait_for(asyncio.shield(task), 5)
            assert service.store.get_attempt(sid, attempt_id).status.value == "cancelled"
            [run_dir] = store.base_dir.iterdir()
            assert (await _wait_terminal(store, run_dir.name)).status == RunStatus.cancelled
            assert ran_worker.is_set() is not before_registration
            repeat = await client.post(f"/sessions/{sid}/cancel", params={"expected_attempt_id": attempt_id})
            assert repeat.json()["status"] == "no_active_loop"

    asyncio.run(exercise())


def test_budget_timeout_leaves_only_the_owning_sessions_runs_cancellable(chat, monkeypatch):
    service, store = chat
    release = threading.Event()
    monkeypatch.setattr("src.tools.swarm_tool._max_wait_seconds", lambda: 0)

    def worker(*args, cancel_event, **kwargs):
        deadline = time.monotonic() + 6
        while not release.is_set() and time.monotonic() < deadline:
            if cancel_event.wait(.02):
                return WorkerResult(status="cancelled", summary="")
        return WorkerResult(status="completed", summary="Done")

    monkeypatch.setattr(rt, "run_worker", worker)

    def launch(owner):
        result = json.loads(SwarmTool(default_session_id=owner).execute(prompt="review"))
        assert result["wait_budget_exhausted"] is True
        return result["run_id"]

    async def exercise():
        runs = []
        try:
            runs = [launch("chat-a"), launch("chat-a"), launch("chat-b"), launch(None)]
            assert service.cancel_current("chat-a")
            for rid in runs[:2]:
                assert (await _wait_terminal(store, rid)).status == RunStatus.cancelled
            assert not service.cancel_current("chat-a")
            # A new turn in this session does not inherit the previous stop.
            runs.append(launch("chat-a"))
        finally:
            release.set()
        for rid in runs[2:]:
            assert (await _wait_terminal(store, rid)).status == RunStatus.completed

    asyncio.run(exercise())
