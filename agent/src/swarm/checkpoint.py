"""Host-owned task checkpoints for continuing interrupted research."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import tempfile

from src.tools.redaction import RESULT_SINK, redact_payload, redact_tool_result

logger = logging.getLogger(__name__)


def path_for(run_dir: Path, task_id: str) -> Path:
    # Hashing keeps task identifiers portable and outside tool-written artifacts.
    name = hashlib.sha256(task_id.encode()).hexdigest() + ".json"
    return run_dir / "checkpoints" / name


def _safe_location(run_dir: Path, path: Path) -> bool:
    try:
        return not (run_dir.is_symlink() or path.parent.is_symlink() or path.is_symlink())
    except OSError:
        return False


def exists(run_dir: Path, task_id: str) -> bool:
    path = path_for(run_dir, task_id)
    try:
        return _safe_location(run_dir, path) and path.is_file()
    except OSError:
        return False


def context_key(messages: list[dict], schema: list[dict], model: str) -> str:
    prompt = re.sub(r"(## Current Date & Time\n\nToday is )[^\n]+",
                    r"\1<current time>", messages[0]["content"], count=1)
    inputs = [prompt, messages[1:], schema, model]
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _discard(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not remove checkpoint file", exc_info=True)


def _write(run_dir: Path, task_id: str, data: dict) -> bool:
    path = path_for(run_dir, task_id)
    if not _safe_location(run_dir, path):
        return False
    tmp = None
    try:
        path.parent.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            json.dump(data, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True
    except (OSError, ValueError, TypeError, RecursionError):
        logger.warning("Could not save checkpoint for %s", task_id, exc_info=True)
        # An older snapshot might predate a tool dispatch.
        _discard(path)
        return False
    finally:
        if tmp is not None:
            _discard(tmp)


def _safe_messages(messages: list[dict]) -> list[dict]:
    # Tool arguments and receipts are themselves JSON strings in model history.
    # Scrub their decoded fields with the same rules as the corresponding tools.
    safe = []
    for original in messages:
        message = redact_payload(original, sink=RESULT_SINK)
        if isinstance(message.get("content"), str):
            message["content"] = redact_tool_result(original["content"])
        for envelope in (message, message.get("additional_kwargs", {})):
            for call in envelope.get("tool_calls", []):
                function = call["function"]
                args = json.loads(function["arguments"])
                function["arguments"] = json.dumps(redact_payload(args), ensure_ascii=False)
        safe.append(message)
    return safe


def save(run_dir: Path, task_id: str, *, key: str, messages: list[dict],
         last_content: str, data_tool_calls: int, loaded_tools: list[str]) -> None:
    try:
        history = _safe_messages(messages)
        last = redact_tool_result(last_content)
    except (AttributeError, KeyError, ValueError, TypeError, RecursionError):
        # A malformed provider payload must not replace a valid tool decision
        # with an older checkpoint on retry.
        path = path_for(run_dir, task_id)
        if _safe_location(run_dir, path):
            _discard(path)
        return
    _write(run_dir, task_id, {
        "version": 1, "key": key, "run_dir": str(run_dir.resolve()), "task_id": task_id,
        "messages": history, "last_content": last, "data_tool_calls": data_tool_calls,
        "loaded_tools": loaded_tools,
    })


def _read(run_dir: Path, task_id: str) -> dict | None:
    path = path_for(run_dir, task_id)
    if not exists(run_dir, task_id):
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
            or data.get("task_id") != task_id or data.get("run_dir") != str(run_dir.resolve())
            or not isinstance(data.get("key"), str) or not isinstance(data.get("last_content"), str)
            or type(data.get("data_tool_calls")) is not int or data["data_tool_calls"] < 0
            or not isinstance(data.get("loaded_tools"), list)
            or not all(isinstance(v, str) and v for v in data["loaded_tools"])):
        return None
    # Previously written snapshots also pass through the current redactor.
    try:
        data["messages"] = _safe_messages(data["messages"])
        data["last_content"] = redact_tool_result(data["last_content"])
    except (AttributeError, KeyError, ValueError, TypeError, RecursionError):
        return None
    return data


def _pending_calls(messages: object) -> dict[str, str] | None:
    """Only the trailing batch may be missing tool results."""
    if not isinstance(messages, list) or len(messages) < 2:
        return None
    pending: dict[str, str] = {}
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            return None
        role = message.get("role")
        if index < 2 and role != ("system", "user")[index]:
            return None
        if role not in ("system", "user", "assistant", "tool") or (role == "system" and index > 0):
            return None
        calls = message.get("tool_calls", [])
        if not isinstance(calls, list) or (calls and role != "assistant"):
            return None
        additional = message.get("additional_kwargs", {})
        if not isinstance(additional, dict) or additional.get("tool_calls", calls) != calls:
            return None
        if not isinstance(message.get("content"), str) and not (calls and message.get("content") is None):
            return None
        if role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or call_id not in pending:
                return None
            expected = pending.pop(call_id)
            if message.get("name", expected) != expected:
                return None
            continue
        if pending:
            return None
        for call in calls:
            if not isinstance(call, dict) or call.get("type", "function") != "function":
                return None
            call_id = call.get("id")
            function = call.get("function")
            if (not isinstance(call_id, str) or not call_id or call_id in pending
                    or not isinstance(function, dict) or not isinstance(function.get("name"), str)
                    or not function["name"] or not isinstance(function.get("arguments"), str)):
                return None
            try:
                if not isinstance(json.loads(function["arguments"]), dict):
                    return None
            except (ValueError, RecursionError):
                return None
            pending[call_id] = function["name"]
    return pending


_OFFLOAD_PREFIX = "[Worker context result saved: "


def _rehome(value, previous: str, current: str):
    """Relocate artifact paths, including paths in serialized arguments and receipts."""
    if isinstance(value, list):
        return [_rehome(item, previous, current) for item in value]
    if isinstance(value, dict):
        return {name: _rehome(item, previous, current) for name, item in value.items()}
    if not isinstance(value, str):
        return value

    if value.startswith(_OFFLOAD_PREFIX):
        try:
            paths, end = json.JSONDecoder().raw_decode(value[len(_OFFLOAD_PREFIX):])
        except ValueError:
            return value
        if isinstance(paths, list) and all(isinstance(p, str) for p in paths):
            moved = _rehome(paths, previous, current)
            return _OFFLOAD_PREFIX + json.dumps(moved, ensure_ascii=False) + value[len(_OFFLOAD_PREFIX) + end:]
    if value.lstrip().startswith(("{", "[")):
        try:
            payload = json.loads(value)
        except ValueError:
            return value
        moved = _rehome(payload, previous, current)
        return value if moved == payload else json.dumps(moved, ensure_ascii=False)
    path_type = PureWindowsPath if PureWindowsPath(previous).is_absolute() else PurePosixPath
    path, old = path_type(value), path_type(previous)
    if ".." not in path.parts and path.is_relative_to(old / "artifacts"):
        target_type = PureWindowsPath if PureWindowsPath(current).is_absolute() else PurePosixPath
        return str(target_type(current).joinpath(*path.relative_to(old).parts))
    return value


def transfer(previous: Path, current: Path, task_id: str) -> bool:
    """Transfer a verified source snapshot and bind it to its new owner directory."""
    data = _read(previous, task_id)
    if data is None or _pending_calls(data.get("messages")) is None:
        return False
    new_root = str(current.resolve())
    try:
        data["messages"] = _rehome(data["messages"], data["run_dir"], new_root)
        data["last_content"] = _rehome(data["last_content"], data["run_dir"], new_root)
    except (ValueError, RecursionError):
        return False
    data["run_dir"] = new_root
    return _write(current, task_id, data)


def restore(run_dir: Path, task_id: str, key: str, system: dict):
    data = _read(run_dir, task_id)
    if data is None or data["key"] != key:
        return None
    messages = data.get("messages")
    pending = _pending_calls(messages)
    if pending is None:
        return None
    messages[0] = system
    # Disclose interrupted calls once. Resumption never dispatches them again.
    for call_id, name in pending.items():
        messages.append({"role": "tool", "tool_call_id": call_id, "name": name,
                         "content": json.dumps({"status": "error", "error_code": "interrupted_tool_result",
                                                "message": "Outcome unknown. Inspect existing state before retrying a tool with side effects."})})
    last = data["last_content"]
    if last and not any(m.get("role") == "assistant" and m.get("content") == last for m in messages):
        messages.append({"role": "assistant", "content": last})
    messages.append({"role": "user", "content": "Continue the interrupted research from the recorded evidence and artifacts. Finish the remaining work."})
    return messages, last, data["data_tool_calls"], data["loaded_tools"]
