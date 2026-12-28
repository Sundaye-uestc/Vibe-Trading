"""Conversation forks copy one committed prefix without active execution state."""

from __future__ import annotations

import asyncio
import json

import pytest

from src.session.events import EventBus
from src.session.fork import fork_session
from src.session.models import Attempt, AttemptStatus, AuthMethod, Message, Principal
from src.session.search import SessionSearchIndex
from src.session.service import SessionBusyError, SessionService
from src.session.store import SessionStore


@pytest.fixture
def context(tmp_path, monkeypatch):
    index = SessionSearchIndex(tmp_path / "search.db")
    monkeypatch.setattr("src.session.service.get_shared_index", lambda: index)
    svc = SessionService(SessionStore(tmp_path / "sessions"), EventBus(), tmp_path / "runs")
    session = svc.create_session(
        title="研究", config={"include_shell_tools": True, "reasoning_effort": "high",
                            "mcpServers": {"private": {"command": "private-command"}}},
        owner=Principal("local", AuthMethod.LOOPBACK_TRUST),
    )
    try:
        yield svc, session
    finally:
        index.close()


def _turn(svc, session, question="question", answer="prefixword"):
    sid = session.session_id
    attempt = Attempt(session_id=sid, prompt=question, run_dir="/private/old-run")
    attempt.mark_running()
    attempt.mark_completed(answer)
    svc.store.create_attempt(attempt)
    reply = Message(
        session_id=sid, role="assistant", content=answer, linked_attempt_id=attempt.attempt_id,
        metadata={"status": "completed", "run_id": "old-run", "reasoning_effort": "low",
                  "approval_id": "private-approval", "degraded": False},
        tool_trail=[{"tool": "bash", "status": "ok", "arguments": {"command": "private-command"},
                     "preview": "private-preview", "elapsed_ms": 8}],
    )
    svc.store.append_message(Message(session_id=sid, role="user", content=question))
    svc.store.append_message(reply)
    session.last_attempt_id = attempt.attempt_id
    svc.store.update_session(session)
    return reply


@pytest.mark.parametrize("by_message_id", [True, False])
def test_forks_only_selected_prefix_and_replays_independently(context, monkeypatch, by_message_id):
    svc, source = context
    first = _turn(svc, source)
    _turn(svc, source, "later question", "laterword")
    root = svc.store.base_dir / source.session_id
    (root / "pending_inputs.json").write_text('{"inputs": []}')
    (root / "trace.jsonl").write_text("private-trace\n")
    before = (root / "messages.jsonl").read_bytes()
    turn_id = first.message_id if by_message_id else first.linked_attempt_id
    fork = fork_session(svc, source.session_id, turn_id, title="  新思路  ")
    sid = fork.session_id
    assert fork.title == "新思路"
    assert svc.get_session(sid) == fork
    assert fork.owner == source.owner
    assert fork.config == {
        "reasoning_effort": "low", "forked_from_session_id": source.session_id,
        "forked_from_turn_id": first.linked_attempt_id,
    }
    messages = svc.get_messages(sid)
    assert [msg.content for msg in messages] == ["question", "prefixword"]
    assert messages[-1].tool_trail == [{"tool": "bash", "status": "ok", "elapsed_ms": 8}]
    assert not {m.message_id for m in messages} & {m.message_id for m in svc.get_messages(source.session_id)}
    assert all(m.session_id == sid for m in messages)
    assert messages[-1].linked_attempt_id == fork.last_attempt_id != first.linked_attempt_id
    attempt = svc.store.get_attempt(sid, fork.last_attempt_id)
    assert attempt.status == AttemptStatus.COMPLETED and attempt.run_dir is None
    assert attempt.summary == first.content and attempt.prompt == "question"
    assert [m.session_id for m in svc._search_index.search("prefixword")] == [sid]
    assert not svc._search_index.search("laterword")
    event, = svc.event_bus.replay(sid, replay_all=True)
    assert event.event_type == "session.forked" and event.data["source_turn_id"] == first.linked_attempt_id
    assert (root / "messages.jsonl").read_bytes() == before
    branch = svc.store.base_dir / sid
    assert not (branch / "pending_inputs.json").exists()
    assert not (branch / "trace.jsonl").exists()
    for f in branch.rglob("*"):
        if f.is_file():
            assert "private-" not in f.read_text()
            assert "old-run" not in f.read_text()

    assert svc.delete_session(source.session_id)
    captured = []

    async def run(attempt, *, messages, **kw):
        assert not kw["include_shell_tools"]
        assert attempt.parent_attempt_id == fork.last_attempt_id
        captured.extend(svc._convert_messages_to_history(messages))
        return {"status": "success", "content": "answer"}

    monkeypatch.setattr(svc, "_run_with_agent", run)

    async def follow_up():
        await svc.send_message(sid, "follow-up")
        await svc._active_tasks[sid]

    asyncio.run(follow_up())
    assert [m["content"] for m in captured] == ["question", "prefixword"]
    assert svc.get_messages(sid)[-1].content == "answer"


def test_compaction_through_references_are_local_and_earlier_turns_remain_forkable(context):
    svc, source = context
    old = _turn(svc, source, "A", "first")
    _turn(svc, source, "B", "second")
    marker = Message(
        session_id=source.session_id, role="system", content="summary",
        metadata={"type": "compaction", "through": old.message_id,
                  "recovery_evidence": [{"text": "private-trace"}]},
    )
    svc.store.append_message(marker)
    latest = _turn(svc, source, "C", "third")
    branch = fork_session(svc, source.session_id, latest.linked_attempt_id)
    copied = svc.get_messages(branch.session_id)
    assert copied[4].metadata == {"type": "compaction", "through": copied[1].message_id}
    history = svc._convert_messages_to_history(copied + [Message(role="user", content="next")])
    assert [m["content"] for m in history] == [
        "[Conversation compressed — handoff summary]\n\nsummary", "B", "second", "C", "third",
    ]
    earlier = fork_session(svc, branch.session_id, copied[1].linked_attempt_id)
    assert [m.content for m in svc.get_messages(earlier.session_id)] == ["A", "first"]


def test_legacy_complete_message_and_later_running_turn(context):
    svc, source = context
    sid = source.session_id
    for i in range(104):
        svc.store.append_message(Message(session_id=sid, role="user" if i % 2 == 0 else "assistant",
                                         content=f"message {i}"))
    reply = svc.store.get_messages(sid, limit=None)[101]
    running = Attempt(session_id=sid, prompt="unfinished")
    running.mark_running()
    svc.store.create_attempt(running)
    fork = fork_session(svc, sid, reply.message_id)
    assert len(svc.store.get_messages(fork.session_id, limit=None)) == 102
    assert fork.config["reasoning_effort"] == "high"
    assert fork.title == "研究 (fork)"
    with pytest.raises(SessionBusyError):
        fork_session(svc, sid, running.attempt_id)


@pytest.mark.parametrize("bad_id", ["../escape", "foo/bar", "a\nb", "..", ""])
def test_rejects_invalid_id_before_store_lookup(context, bad_id):
    svc, source = context
    with pytest.raises(ValueError):
        fork_session(svc, bad_id, "turn")
    with pytest.raises(ValueError):
        fork_session(svc, source.session_id, bad_id)


def test_missing_or_incomplete_turn_does_not_create_a_branch(context):
    svc, source = context
    with pytest.raises(LookupError):
        fork_session(svc, "missing", "missing")
    with pytest.raises(LookupError):
        fork_session(svc, source.session_id, "missing")
    for status in ("running", "interrupted", "failed", "cancelled"):
        msg = Message(session_id=source.session_id, role="assistant", content="no", metadata={"status": status})
        svc.store.append_message(msg)
        with pytest.raises(SessionBusyError):
            fork_session(svc, source.session_id, msg.message_id)
    assert svc.list_sessions() == [source]


def test_unsafe_stored_link_is_rejected(context):
    svc, source = context
    msg = _turn(svc, source)
    directory = svc.store.base_dir / source.session_id
    (svc.store.base_dir / "other").symlink_to(directory, target_is_directory=True)
    with pytest.raises(ValueError):
        fork_session(svc, "other", msg.message_id)
    bad = Message(session_id=source.session_id, role="assistant", content="x", linked_attempt_id="../other")
    svc.store.append_message(bad)
    with pytest.raises(ValueError):
        fork_session(svc, source.session_id, bad.message_id)


@pytest.mark.parametrize("failure", ["write", "index"])
def test_failed_fork_does_not_leave_an_index_or_visible_transcript(context, monkeypatch, failure):
    svc, source = context
    msg = _turn(svc, source)

    def fail(*args):
        raise OSError("write failed")

    if failure == "write":
        monkeypatch.setattr(SessionStore, "append_message", fail)
    else:
        monkeypatch.setattr(svc._search_index, "index_message", fail)
    with pytest.raises(OSError):
        fork_session(svc, source.session_id, msg.message_id)
    assert svc.list_sessions() == [source]
    assert svc._search_index.indexed_session_ids() == {source.session_id}
    assert {p.name for p in svc.store.base_dir.iterdir()} == {source.session_id}
    assert json.loads(svc.store._session_file(source.session_id).read_text()) == source.to_dict()


def test_fork_http_routes_copy_the_visible_prefix_and_reject_open_turns(context, monkeypatch):
    from fastapi.testclient import TestClient

    import api_server

    svc, source = context
    monkeypatch.setattr(api_server, "_get_session_service", lambda: svc)
    earlier = _turn(svc, source, "initial", "first")
    _turn(svc, source, "new question", "later answer")
    active = Attempt(session_id=source.session_id, prompt="still running")
    active.mark_running()
    svc.store.create_attempt(active)
    client = TestClient(api_server.app, client=("127.0.0.1", 50000))
    path = f"/sessions/{source.session_id}/fork"
    response = client.post(path, json={"turn_id": earlier.linked_attempt_id, "title": "alternate"})
    assert response.status_code == 201
    branch = response.json()
    assert branch["session_id"] != source.session_id
    assert branch["title"] == "alternate"
    assert branch["reasoning_effort"] == "low"
    items = client.get(f"/sessions/{branch['session_id']}/messages").json()
    assert [m["content"] for m in items] == ["initial", "first"]
    assert items[-1]["linked_attempt_id"] == branch["last_attempt_id"]
    assert client.post(path, json={"turn_id": active.attempt_id}).status_code == 409
    assert client.post(path, json={"turn_id": "unknown"}).status_code == 404
    assert client.post(path, json={"turn_id": "../other"}).status_code == 422
