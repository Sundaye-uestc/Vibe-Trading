"""The duplex terminal uses the single local HTTP owner of the conversation."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from cli.commands import duplex


def test_cli_dispatch(monkeypatch):
    from cli import _legacy

    run = Mock(return_value=0)
    monkeypatch.setattr(duplex, "run", run)
    assert _legacy.main(["duplex", "--session", "old", "--port", "9001"]) == 0
    run.assert_called_once_with("old", 9001)


def test_standard_repl_forks_by_id_without_switching_or_copying_pending_state(monkeypatch):
    from cli.main import InteractiveContext, _dispatch_slash

    fork = AsyncMock(return_value="other")
    monkeypatch.setattr(duplex, "fork_current", fork)
    ctx = InteractiveContext(session_id="mine", pending_prompt="pending")
    assert _dispatch_slash("/fork old alternate view", ctx) == 0
    fork.assert_awaited_once_with("mine", "old alternate view")
    assert ctx.session_id == "mine" and ctx.pending_prompt == "pending"


def test_duplex_sends_local_bearer_only_and_refuses_external_redirects(monkeypatch):
    monkeypatch.setenv("API_AUTH_KEY", "only-for-local")
    monkeypatch.setenv("VIBE_TRADING_API_URL", "http://127.0.0.1:9432")
    client = duplex._client()
    assert client.base_url.port == 9432
    assert client.headers["Authorization"] == "Bearer only-for-local"
    assert not client.follow_redirects and not client.trust_env
    asyncio.run(client.aclose())
    monkeypatch.setenv("VIBE_TRADING_API_URL", "https://outside.invalid")
    with pytest.raises(duplex.DuplexError):
        duplex._client()
    override = duplex._client(8899)
    assert override.base_url.host == "127.0.0.1" and override.base_url.port == 8899
    asyncio.run(override.aclose())


@pytest.mark.parametrize("arg", ["/discard ../item", "/cancel task/name", "/fork ../turn", "/fork a?b"])
def test_ids_are_validated_before_dispatch(arg):
    with pytest.raises(duplex.DuplexError):
        asyncio.run(duplex._command(None, "safe", arg, set()))


def test_session_commands_use_real_http_queue_and_fork_without_shell(monkeypatch, tmp_path, capsys):
    import api_server
    from src.session.events import EventBus
    from src.session.service import SessionService
    from src.session.store import SessionStore

    index = Mock(spec=["index_message", "index_session", "remove_session"])
    monkeypatch.setattr("src.session.service.get_shared_index", lambda: index)
    service = SessionService(SessionStore(tmp_path / "sessions"), EventBus(), tmp_path / "runs")
    monkeypatch.setattr(api_server, "_get_session_service", lambda: service)
    monkeypatch.setattr(api_server, "_shell_tools_enabled_for_request", lambda _: True)
    arrivals = []
    start = asyncio.Event()

    async def execute(attempt, *, include_shell_tools, **kwargs):
        arrivals.append((attempt.prompt, include_shell_tools))
        if attempt.prompt == "first":
            start.set()
            await asyncio.Event().wait()
        return {"status": "success", "content": "Done."}

    monkeypatch.setattr(service, "_run_with_agent", execute)

    async def scenario():
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8899",
                                     transport=httpx.ASGITransport(app=api_server.app)) as client:
            sid = service.create_session().session_id
            seen = set()

            async def send(line):
                return await duplex._command(client, sid, line, seen)

            assert await send("first") == sid
            await asyncio.wait_for(start.wait(), 2)
            await send("continuation")
            await send("discard this")
            await send("/jobs")
            await send("/pending")
            one, two = service.pending_inputs.public_items(sid)
            assert one["content"] == "continuation"
            await send("/discard " + two["input_id"])
            assert service.pending_inputs.public_items(sid) == [one]
            task = service._active_tasks[sid]
            await send("/cancel")
            await asyncio.gather(task, return_exceptions=True)
            assert service.pending_inputs.public_items(sid) == [one]
            await send("/continue")
            if sid in service._active_tasks:
                await service._active_tasks[sid]
            assert arrivals == [("first", False), ("continuation", False)]
            await send("/history")
            branch = await send("/fork")
            assert branch != sid
            assert service.get_messages(branch)[-1].content == "Done."

    asyncio.run(scenario())
    output = capsys.readouterr().out
    assert "Queued #1" in output and "Queued #2" in output
    assert "Done." in output and "Pending message discarded" in output


def test_interactive_branch_keeps_sending_to_the_selected_session(monkeypatch, capsys):
    calls = []

    def mock(request):
        path = request.url.path
        if path == "/sessions":
            return httpx.Response(201, json={"session_id": "a"})
        if path.endswith("/activity"):
            return httpx.Response(200, json={"attempt_id": None, "pending_count": 0, "background_tasks": []})
        if path.endswith("/events"):
            return httpx.Response(200, text="")
        if path.endswith("/messages") and request.method == "GET":
            return httpx.Response(200, json=[])
        calls.append((path, json.loads(request.content)))
        if path == "/sessions/a/fork":
            return httpx.Response(201, json={"session_id": "b"})
        return httpx.Response(200, json={"attempt_id": "turn"})

    lines = iter(["/fork origin 两种 假设", "follow up", "/quit"])
    monkeypatch.setattr(duplex.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    monkeypatch.setattr("builtins.input", lambda: next(lines))
    monkeypatch.setattr(duplex, "_client", lambda port: httpx.AsyncClient(
        base_url="http://127.0.0.1", transport=httpx.MockTransport(mock)))
    assert duplex.run(None) == 0
    assert calls == [
        ("/sessions/a/fork", {"turn_id": "origin", "title": "两种 假设"}),
        ("/sessions/b/messages", {"content": "follow up", "include_shell_tools": False}),
    ]
    assert "Session b" in capsys.readouterr().out


def test_sse_replays_committed_replies_once_and_does_not_render_control_sequences(capsys):
    def mock(request):
        if request.url.path.endswith("/events"):
            return httpx.Response(200, text=(
                'event: input.delivered\ndata: {"input_id":"queue-1"}\n\n'
                'event: attempt.completed\ndata: {}\n\n' * 2
            ))
        return httpx.Response(200, json=[
            {"message_id": "m", "role": "assistant", "content": "answer\033[1m", "linked_attempt_id": "turn"}
        ])

    async def scenario():
        async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.MockTransport(mock)) as client:
            await duplex._listen(client, "session", set())

    asyncio.run(scenario())
    output = capsys.readouterr().out
    assert output.count("[turn] answer") == 1
    assert "queue-1" in output and "\033" not in output
