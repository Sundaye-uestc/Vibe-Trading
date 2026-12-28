"""Run the interactive API against real turn, mailbox and transcript storage."""

from __future__ import annotations

import asyncio
import copy
import json
import queue
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

import api_server
from src.agent.context import ContextBuilder
from src.agent.tools import BaseTool, ToolRegistry
from src.config.accessor import get_env_config
from src.providers.chat import LLMResponse, ToolCallRequest
from src.session.background import SessionBackground, TurnBackground
from src.session.events import EventBus
from src.session.models import Message
from src.session.pending_inputs import MAX_PENDING_INPUTS
from src.session.service import SessionBusyError, SessionService
from src.session.store import SessionStore


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr("src.session.service.get_shared_index", lambda: Mock(spec=["index_message", "index_session", "remove_session"]))
    store = SessionStore(tmp_path / "sessions")
    svc = SessionService(store, EventBus(), tmp_path / "runs")
    monkeypatch.setattr(api_server, "_get_session_service", lambda: svc)
    monkeypatch.setattr(api_server, "_shell_tools_enabled_for_request", lambda _: True)
    monkeypatch.setattr("src.agent.loop.SESSIONS_DIR", store.base_dir)
    monkeypatch.setattr("src.agent.loop.RUNS_DIR", tmp_path / "runs")
    sid = svc.create_session("source").session_id
    events = []
    svc.event_bus.add_listener(events.append)
    return SimpleNamespace(service=svc, store=store, sid=sid, events=events, path=f"/sessions/{sid}")


def client():
    return httpx.AsyncClient(base_url="http://127.0.0.1:8899", transport=httpx.ASGITransport(app=api_server.app))


async def until(condition):
    async with asyncio.timeout(6):
        while not condition():
            await asyncio.sleep(.01)


def test_api_queues_fifo_joins_once_and_rejects_a_full_queue(host, monkeypatch):
    service, sid = host.service, host.sid
    release = asyncio.Event()
    received = []

    async def run(attempt, **kw):
        await release.wait()
        received.extend(service.duplex.deliver(sid, attempt.attempt_id))
        return {"status": "success", "content": "done"}

    monkeypatch.setattr(service, "_run_with_agent", run)

    async def scenario():
        async with client() as c:
            path = host.path + "/messages"
            first = (await c.post(path, json={"content": "first"})).json()
            items = []
            for i in range(MAX_PENDING_INPUTS):
                res = await c.post(path, json={"content": f"edit {i}"})
                assert res.status_code == 202
                items.append(res.json())
                assert items[-1]["position"] == i + 1
                assert items[-1]["attempt_id"] == first["attempt_id"]
            assert (await c.post(path, json={"content": "overflow"})).status_code == 409
            assert (await c.post(path, json={"content": ""})).status_code == 422
            assert (await c.post(path, json={"content": "x" * 5001})).status_code == 422
            assert (await c.get("/sessions/activity")).json()["items"][0]["pending_count"] == MAX_PENDING_INPUTS
            assert (await c.delete(host.path)).status_code == 409
            with pytest.raises(SessionBusyError):
                await service.send_message(sid, "non-interactive")
            assert (await c.post(host.path + "/compact")).status_code == 409
            assert (await c.post(host.path + "/fork", json={"turn_id": first["attempt_id"]})).status_code == 409
            pending = host.path + "/pending-inputs"
            assert len((await c.get(pending)).json()["items"]) == MAX_PENDING_INPUTS
            discard = pending + "/" + items[0]["input_id"]
            assert (await c.delete(discard)).status_code == 200
            assert (await c.delete(discard)).status_code == 404
            release.set()
            await service._active_tasks[sid]
            assert (await c.get(pending)).json() == {"items": []}
            assert (await c.get("/sessions/activity")).json() == {"items": []}

    asyncio.run(scenario())
    assert [m["content"] for m in received] == [f"edit {i}" for i in range(1, MAX_PENDING_INPUTS)]
    delivered = [e.data for e in host.events if e.event_type == "input.delivered"]
    messages = host.store.get_messages(sid)
    assert [e["message_id"] for e in delivered] == [m.message_id for m in messages[1:-1]]
    assert len(host.store.list_attempts()) == 1


def test_late_input_and_reduced_privileges_start_separate_turns(host, monkeypatch):
    svc, sid = host.service, host.sid
    calls = []

    async def run(attempt, include_shell_tools, **kw):
        calls.append((attempt.prompt, include_shell_tools))
        if len(calls) == 1:
            async with client() as c:
                for extra in ({"content": "unprivileged", "include_shell_tools": False},
                              {"content": "other effort", "reasoning_effort": "high"}):
                    assert (await c.post(host.path + "/messages", json=extra)).status_code == 202
        assert not svc.duplex.deliver(sid, attempt.attempt_id)
        return {"status": "success", "content": "answer"}

    monkeypatch.setattr(svc, "_run_with_agent", run)

    async def scenario():
        await svc.send_message(sid, "start", include_shell_tools=True, queue_if_busy=True)
        await until(lambda: sid not in svc._inflight)

    asyncio.run(scenario())
    assert calls == [("start", True), ("unprivileged", False), ("other effort", True)]
    assert [m.role for m in host.store.get_messages(sid)] == ["user", "assistant"] * 3
    assert svc.get_session(sid).config["reasoning_effort"] == "high"


def test_stop_preserves_waiting_messages_and_resume_is_explicit(host, monkeypatch):
    svc, sid = host.service, host.sid

    async def wait(*args, **kw):
        await asyncio.Event().wait()

    monkeypatch.setattr(svc, "_run_with_agent", wait)

    async def scenario():
        await svc.send_message(sid, "go", queue_if_busy=True)
        item = await svc.send_message(sid, "keep me", queue_if_busy=True)
        async with client() as c:
            res = (await c.post(host.path + "/cancel")).json()
            assert res["pending_inputs"][0]["input_id"] == item["input_id"]
            await until(lambda: sid not in svc._inflight)
            assert len(host.store.list_attempts()) == 1
            assert (await c.post(host.path + "/compact")).status_code == 409

            async def done(attempt, **kw):
                assert attempt.prompt == "keep me"
                return {"status": "success", "content": "resumed"}

            monkeypatch.setattr(svc, "_run_with_agent", done)
            response = await c.post(host.path + "/pending-inputs/resume")
            assert response.status_code == 200
            assert response.json()["message_id"] == item["input_id"]
            await until(lambda: sid not in svc._inflight)
            assert not svc.pending_inputs.list(sid)
            assert (await c.post(host.path + "/pending-inputs/resume")).status_code == 409

    asyncio.run(scenario())


@pytest.mark.parametrize("delivered", [True, False])
def test_restart_reconciles_by_id_even_if_user_repeats_text(host, delivered):
    sid, store = host.sid, host.store
    pending = host.service.pending_inputs
    item, _ = pending.add(sid, "repeat", queued_during="old", include_shell_tools=False,
                          reasoning_effort=None, notify_on_completion=False)
    assert pending.claim_next(sid, "old")
    store.append_message(Message(session_id=sid, role="user", content="repeat",
                                 metadata={"input_id": item.input_id if delivered else "another"}))
    assert not pending.discard(sid, item.input_id)
    restarted = SessionService(store, EventBus(), host.service.runs_dir)
    rows = restarted.pending_inputs.public_items(sid)
    assert rows == ([] if delivered else [item.public()])


def test_ready_mailbox_and_cancel_are_scoped_and_drop_late_results(host):
    sid, service = host.sid, host.service
    other = service.create_session("other").session_id
    box = service.duplex.mailbox(sid)
    turn = TurnBackground(box, "original", threading.Event(), threading.Event())
    turn.steering.set()
    values = queue.Queue()
    receipt = json.loads(turn.wait("lookup", {"query": "a"}, "1", values, None, threading.Event())[0])
    tid = receipt["task_id"]
    assert json.loads(turn.running_receipt("lookup", {"query": "a"})) == receipt
    assert not service.duplex.mailbox(other).running_receipt("different")
    assert SessionBackground(host.store, sid, lambda: None).completed()[0]["status"] == "interrupted"

    async def scenario():
        async with client() as c:
            assert (await c.post(f"/sessions/{other}/background/{tid}/cancel")).status_code == 404
            assert (await c.post(f"/sessions/{sid}/background/{tid}/cancel")).status_code == 200

    asyncio.run(scenario())
    values.put(('{"result":"late"}', None))
    assert box.public_items() == []


def test_active_replay_skips_previous_attempt_and_still_delivers_live_turns():
    async def scenario():
        bus = EventBus()
        bus.set_loop(asyncio.get_running_loop())
        old = bus.emit("s", "text_delta", {"attempt_id": "old"})
        bus.emit("s", "text_delta", {"attempt_id": "new"})
        stream = bus.subscribe("s", replay_all=True, replay_attempt_id="new")
        assert (await anext(stream)).data["attempt_id"] == "new"
        bus.emit("s", "text_delta", {"attempt_id": "next"})
        assert (await anext(stream)).data["attempt_id"] == "next"
        await stream.aclose()
        stream = bus.subscribe("s", last_event_id=old.event_id)
        assert (await anext(stream)).data["attempt_id"] == "new"
        await stream.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("auto_wake", [True, False])
def test_running_read_can_be_redirected_and_reported_once_without_more_tools(host, monkeypatch, auto_wake):
    """Use the real service, kernel, thread handoff, API and restartable records."""
    service, sid = host.service, host.sid
    gate, entered = threading.Event(), threading.Event()
    requests = []
    executed = []
    tuning = get_env_config().agent_tuning
    monkeypatch.setattr(tuning, "vibe_trading_background_after_seconds", 30)
    monkeypatch.setattr(tuning, "vibe_trading_background_wake", auto_wake)
    monkeypatch.setattr(ContextBuilder, "build_messages",
                        lambda self, text, history=None: [{"role": "system", "content": "Research"},
                            *(history or []), {"role": "user", "content": text}])

    class Probe(BaseTool):
        background_safe = True

        def __init__(self):
            self.name = "probe"

        def execute(self, **kw):
            executed.append(self.name)
            entered.set()
            assert gate.wait(5)
            return '{"status":"ok","observation":"violet"}'

    def registry(**kw):
        reg = ToolRegistry()
        reg.register(Probe())
        return reg

    def chat(messages, tools=None, **kw):
        requests.append((copy.deepcopy(messages), tools))
        if len(requests) == 1:
            return LLMResponse(tool_calls=[ToolCallRequest("read", "probe", {})])
        return LLMResponse(content="Revised" if len(requests) == 2 else "Report ready")

    monkeypatch.setattr("src.tools.build_registry", registry)
    monkeypatch.setattr("src.providers.chat.ChatLLM", lambda **kw: SimpleNamespace(stream_chat=chat, model_name="offline"))

    async def scenario():
        try:
            async with client() as c:
                response = await c.post(host.path + "/messages", json={"content": "Read"})
                assert response.status_code == 200
                assert await asyncio.to_thread(entered.wait, 4)
                response = await c.post(host.path + "/messages", json={"content": "Use an alternative"})
                assert response.status_code == 202
                await until(lambda: sid not in service._inflight)
                assert len(requests) == 2
                assert requests[1][0][-1]["content"] == "Use an alternative"
                assert "violet" not in str(requests[1])
                status = (await c.get(host.path + "/activity")).json()
                assert status["background_tasks"][0]["status"] == "running"
                gate.set()
                await until(lambda: service.duplex.mailbox(sid).completed() or len(requests) >= 3)
                if not auto_wake:
                    await asyncio.sleep(.2)
                    assert len(requests) == 2
                    assert (await c.post(host.path + "/pending-inputs/resume")).status_code == 200
                await until(lambda: sid not in service._inflight and len(requests) >= 3)
                assert not service.duplex.mailbox(sid).public_items()
        finally:
            gate.set()

    asyncio.run(scenario())
    assert len(requests) == 3
    assert requests[2][1] is None
    assert "violet" in str(requests[2][0])
    assert executed == ["probe"]
    messages = host.store.get_messages(sid)
    assert [m.content for m in messages] == ["Read", "Use an alternative", "Revised", "Report ready"]
    assert messages[-1].metadata["origin"] == "background"


def _handoff(service, sid, attempt_id, name):
    steering = threading.Event()
    steering.set()
    box = service.duplex.mailbox(sid)
    task = TurnBackground(box, attempt_id, threading.Event(), steering)
    output = queue.Queue()
    receipt, _ = task.wait(name, {}, "read", output, 20, threading.Event())
    assert json.loads(receipt)["status"] == "background"
    return output


def test_shutdown_keeps_interrupted_work_and_rejects_its_late_result(host):
    svc, sid = host.service, host.sid
    output = _handoff(svc, sid, "a", "read")
    asyncio.run(svc.shutdown())
    output.put(("late", None))
    restarted = SessionService(host.store, EventBus(), svc.runs_dir)
    row, = restarted.duplex.mailbox(sid).completed()
    assert row["status"] == "interrupted"
    assert "late" not in row["result"]
    assert not restarted._active_tasks


def test_stop_in_debounce_window_prevents_new_model_call(host, monkeypatch):
    svc, sid = host.service, host.sid
    calls = []

    async def done(attempt, **kw):
        calls.append(attempt.prompt)
        return {"status": "success", "content": "foreground"}

    monkeypatch.setattr(svc, "_run_with_agent", done)

    async def scenario():
        started = await svc.send_message(sid, "first", queue_if_busy=True)
        await svc._active_tasks[sid]
        ready = _handoff(svc, sid, started["attempt_id"], "lookup")
        slow = _handoff(svc, sid, started["attempt_id"], "other")
        ready.put(('{"status":"ok"}', None))
        await until(lambda: sid in svc.duplex._timers)
        assert svc.cancel_current(sid)
        slow.put(("late", None))
        await asyncio.sleep(.35)
        assert calls == ["first"]
        assert [r["tool"] for r in svc.duplex.mailbox(sid).completed()] == ["lookup"]
        svc.resume_session(sid)
        await svc._active_tasks[sid]
        assert len(calls) == 2
    asyncio.run(scenario())


def test_resume_shell_cap_survives_automatic_successor(host, monkeypatch):
    svc, sid = host.service, host.sid
    for effort in ("low", "high"):
        svc.pending_inputs.add(sid, effort, queued_during="original", include_shell_tools=True,
                               reasoning_effort=effort, notify_on_completion=False)
    grants = []

    async def run(attempt, include_shell_tools, **kw):
        grants.append(include_shell_tools)
        return {"status": "success", "content": "answer"}

    monkeypatch.setattr(svc, "_run_with_agent", run)

    async def scenario():
        svc.resume_session(sid, allow_shell=False)
        await until(lambda: not svc._active_tasks)
    asyncio.run(scenario())
    assert grants == [False, False]


def test_large_background_series_preserves_provenance_and_ending_pair():
    from src.session.background import report_context, _bounded_result

    data = {
        "AAA.US": [{"trade_date": f"2026-12-{day:02d}", "close": day, "extra": "x" * 2500}
                   for day in range(1, 25)],
        "_provenance": {"AAA.US": {"source": "yahoo", "quote_currency": "USD"}},
    }
    result = _bounded_result("get_market_data", json.dumps(data), 48000)
    context = report_context([{"tool": "get_market_data", "status": "ready", "task_id": "job", "result": result}])
    assert json.loads(result)["AAA.US"] == data["AAA.US"][-2:]
    assert "_coverage" in context and "2026-12-24" in context and "USD" in context


def test_parallel_turns_and_forks_share_one_search_index(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from src.session.search import SessionSearchIndex

    index = SessionSearchIndex(tmp_path / "index.db")

    def write(number):
        sid = str(number % 6)
        index.index_session(sid, "thread")
        index.index_message(sid, "user", f"correction {number}")

    try:
        with ThreadPoolExecutor(6) as workers:
            list(workers.map(write, range(150)))
        db = index._get_conn()
        assert db.execute("SELECT count(*) FROM messages").fetchone() == (150,)
        assert db.execute("SELECT message_count FROM sessions").fetchall() == [(25,)] * 6
        assert db.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH 'correction'").fetchone() == (150,)
    finally:
        index.close()
