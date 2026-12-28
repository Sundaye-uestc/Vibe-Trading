"""Non-shell duplex terminal for the running local Vibe-Trading API."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from contextlib import nullcontext, suppress
from urllib.parse import urlsplit

import httpx

from src.config.accessor import get_env_config

_HELP = (
    "/history · /fork [turn_id] [title] · /jobs · /pending · /discard input_id · "
    "/continue · /cancel [task_id] · /quit"
)


class DuplexError(Exception):
    """A safe terminal diagnostic that contains no provider response or headers."""


def _id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise DuplexError("Invalid session, turn or task ID.")
    return value


def _client(port: int | None = None) -> httpx.AsyncClient:
    from cli._legacy import _api_auth_headers
    from src.providers.llm import _ensure_dotenv

    _ensure_dotenv()
    headers = _api_auth_headers()
    api = get_env_config().api
    if port is not None:
        if not 1 <= port <= 65535:
            raise DuplexError("Invalid local API port.")
        url = f"http://127.0.0.1:{port}"
    elif "vibe_trading_api_url" in api.model_fields_set:
        url = api.vibe_trading_api_url.rstrip("/")
    else:
        url = "http://127.0.0.1:8899"
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
                or parsed.username is not None or parsed.query or parsed.fragment or parsed.port == 0):
            raise ValueError
    except ValueError:
        raise DuplexError("Duplex needs a loopback API. Choose a local port with --port.") from None
    return httpx.AsyncClient(base_url=url, headers=headers, timeout=10, trust_env=False, follow_redirects=False)


async def _request(client: httpx.AsyncClient, method: str, path: str, **kwargs):
    try:
        response = await client.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        hint = {
            401: "Check API_AUTH_KEY.", 403: "Check API_AUTH_KEY.",
            404: "Check the session or item ID and restart the updated API.",
            409: "Check /jobs and /pending before retrying.",
            422: "Check the ID, title or message length.",
        }.get(code, "Check the local server.")
        raise DuplexError(f"HTTP {code}. {hint}") from None
    except (httpx.HTTPError, ValueError):
        raise DuplexError("Local API unavailable. Start vibe-trading serve --port 8899 or specify --port.") from None


async def _fork(client: httpx.AsyncClient, sid: str, arg: str) -> str:
    turn, _, title = arg.strip().partition(" ")
    base = f"/sessions/{_id(sid)}"
    if not turn:
        rows = await _request(client, "GET", base + "/messages")
        turn = next((r.get("linked_attempt_id") or r["message_id"] for r in reversed(rows)
                     if r["role"] == "assistant" and (r.get("metadata") or {}).get("status", "completed") == "completed"
                     and not (r.get("metadata") or {}).get("partial")), "")
        if not turn:
            raise DuplexError("No completed reply to fork.")
    branch = await _request(client, "POST", base + "/fork", json={"turn_id": _id(turn), "title": title.strip()})
    return _id(branch["session_id"])


async def fork_current(sid: str, arg: str) -> str:
    """Ask the single session owner to copy through an existing CLI or Web reply."""
    async with _client() as client:
        return await _fork(client, sid, arg)


def _display(line: str) -> None:
    # Untrusted provider prose cannot control the terminal or its clipboard.
    print(re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", line), flush=True)


async def _history(client: httpx.AsyncClient, sid: str, seen: set[str], *, replay: bool = False) -> None:
    rows = await _request(client, "GET", f"/sessions/{sid}/messages", params={"limit": 20})
    for row in rows:
        if row["message_id"] in seen and not replay:
            continue
        seen.add(row["message_id"])
        if row["role"] == "assistant":
            _display(f"[{row.get('linked_attempt_id') or row['message_id']}] {row['content']}")
        elif replay and row["role"] == "user":
            _display(f"> {row['content']}")


async def _jobs(client: httpx.AsyncClient, sid: str) -> dict:
    info = await _request(client, "GET", f"/sessions/{sid}/activity")
    _display(f"Session {sid} · {info['attempt_id'] or 'idle'} · {info['pending_count']} pending")
    for job in info["background_tasks"]:
        _display(f"[{job['status']}] {job['task_id']} {job['tool']}")
    return info


async def _listen(client: httpx.AsyncClient, sid: str, seen: set[str]) -> None:
    """Connect first, then replay durable replies so a fast completion cannot be lost."""
    try:
        async with client.stream("GET", f"/sessions/{sid}/events", timeout=httpx.Timeout(10, read=75)) as response:
            response.raise_for_status()
            await _history(client, sid, seen)
            event = ""
            async for line in response.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    if event in {"attempt.completed", "attempt.failed", "attempt.cancelled"}:
                        await _history(client, sid, seen)
                        if event != "attempt.completed":
                            _display(f"[{event}]")
                    elif event == "background.changed":
                        await _jobs(client, sid)
                    elif event == "input.delivered":
                        _display(f"[delivered] {_id(json.loads(line[5:])['input_id'])}")
    except (httpx.HTTPError, ValueError, KeyError, DuplexError):
        pass
    _display("Live updates disconnected. Use /history and /jobs or reconnect to this session.")


async def _command(client: httpx.AsyncClient, sid: str, text: str, seen: set[str]) -> str:
    """Return the active session ID after the command."""
    from cli.main import _is_halt_turn, _trip_halt_from_repl
    from cli.theme import get_console

    command, _, arg = text.partition(" ")
    arg = arg.strip()
    base = f"/sessions/{_id(sid)}"
    if command.lower() in {"/halt", "/stop"} or _is_halt_turn(text):
        _trip_halt_from_repl(get_console(), reason="duplex terminal halt")
    elif command == "/jobs":
        await _jobs(client, sid)
    elif command == "/pending":
        result = await _request(client, "GET", base + "/pending-inputs")
        if not result["items"]:
            _display("No pending messages.")
        for item in result["items"]:
            _display(f"[{item['status']}] {item['input_id']} {item['content']}")
    elif command == "/discard":
        await _request(client, "DELETE", f"{base}/pending-inputs/{_id(arg)}")
        _display("Pending message discarded.")
    elif command == "/continue":
        await _request(client, "POST", base + "/pending-inputs/resume", params={"include_shell_tools": "false"})
        _display("Resuming pending work.")
    elif command == "/cancel":
        if arg:
            result = await _request(client, "POST", f"{base}/background/{_id(arg)}/cancel")
        else:
            active = await _request(client, "GET", base + "/activity")
            params = {"expected_attempt_id": active["attempt_id"]} if active.get("attempt_id") else {}
            result = await _request(client, "POST", base + "/cancel", params=params)
        _display(f"[{result['status']}]")
    elif command == "/fork":
        return await _fork(client, sid, arg)
    elif command == "/history":
        await _history(client, sid, seen, replay=True)
    elif command.startswith("/"):
        _display(_HELP)
    elif text:
        result = await _request(client, "POST", base + "/messages", json={
            "content": text, "include_shell_tools": False,
        })
        if result.get("status") == "queued":
            _display(f"Queued #{result['position']} · {result['input_id']}")
        else:
            _display(f"Started {result['attempt_id']}")
    return sid


async def _chat(client: httpx.AsyncClient, session_id: str | None) -> int:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.patch_stdout import patch_stdout

    prompt = PromptSession() if sys.stdin.isatty() else None
    sid = (_id(session_id) if session_id is not None
           else _id((await _request(client, "POST", "/sessions", json={}))["session_id"]))
    with patch_stdout() if prompt else nullcontext():
        while True:
            seen: set[str] = set()
            await _jobs(client, sid)
            await _history(client, sid, seen, replay=True)
            _display(_HELP)
            watcher = asyncio.create_task(_listen(client, sid, seen))
            try:
                while True:
                    try:
                        text = (await prompt.prompt_async("> ") if prompt else await asyncio.to_thread(input)).strip()
                    except EOFError:
                        return 0
                    except KeyboardInterrupt:
                        text = "/cancel"
                    if text == "/quit":
                        return 0
                    try:
                        next_id = await _command(client, sid, text, seen)
                    except DuplexError as exc:
                        _display(str(exc))
                        continue
                    if next_id != sid:
                        sid = next_id
                        break
            finally:
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher


def run(session_id: str | None, port: int | None = None) -> int:
    """Use the API's queue and workers without opening a second session store."""
    async def main() -> int:
        async with _client(port) as client:
            return await _chat(client, session_id)

    # The interactive front door directs INFO logs to stdout. HTTP request
    # logs would otherwise overwrite the prompt and duplicate every command.
    logger = logging.getLogger("httpx")
    prior_level = logger.level
    try:
        logger.setLevel(max(logger.getEffectiveLevel(), logging.WARNING))
        return asyncio.run(main())
    except (DuplexError, KeyError, TypeError) as exc:
        print(str(exc) if isinstance(exc, DuplexError) else "Unexpected API response.", file=sys.stderr)
        return 1
    finally:
        logger.setLevel(prior_level)
