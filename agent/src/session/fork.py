"""Create a conversation branch at a committed assistant reply."""

from __future__ import annotations

import logging
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from src.session.models import Attempt, AttemptStatus, Message, Session
from src.session.store import SessionStore

if TYPE_CHECKING:
    from src.session.service import SessionService

logger = logging.getLogger(__name__)
_SAFE_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_REPLY_FIELDS = (
    "status", "degraded", "elapsed_ms", "started_at", "provider", "configured_model",
    "model", "model_source", "reasoning_effort", "partial",
)
_TRAIL_FIELDS = ("tool", "status", "outcome", "elapsed_ms", "timestamp")


def _check_path(root: Path, *parts: str) -> None:
    """Reject links at every level, including the session and attempt directories."""
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("Cannot fork a linked session or attempt")


def _prefix(store: SessionStore, session_id: str, turn_id: str) -> list[Message]:
    from src.session.service import SessionBusyError

    messages = store.get_messages(session_id, limit=None)
    target = next(
        (i for i, m in enumerate(messages) if m.role == "assistant"
         and turn_id in (m.linked_attempt_id, m.message_id)), None,
    )
    # A running turn has no reply yet. Its attempt record distinguishes it
    # from an unknown id. Legacy transcripts can contain only the reply.
    aid = messages[target].linked_attempt_id if target is not None else turn_id
    if aid is not None:
        if not isinstance(aid, str) or not _SAFE_ID.fullmatch(aid):
            raise ValueError("Invalid stored attempt ID")
        _check_path(store.base_dir, session_id, "attempts", aid, "attempt.json")
        attempt = store.get_attempt(session_id, aid)
        if attempt is not None:
            if attempt.session_id != session_id or attempt.attempt_id != aid:
                raise ValueError("Attempt does not match this session")
            if attempt.status != AttemptStatus.COMPLETED:
                raise SessionBusyError("Forking requires a completed turn")
    if target is None:
        raise LookupError("No matching assistant reply")
    selected = messages[:target + 1]
    if any(m.session_id != session_id for m in selected):
        raise ValueError("Message does not match this session")
    metadata = selected[-1].metadata or {}
    if metadata.get("partial") or metadata.get("status", "completed") != "completed":
        raise SessionBusyError("Forking requires a completed reply")
    return selected


def _copy_history(store: SessionStore, branch: Session, messages: list[Message]) -> list[Message]:
    """Re-key the transcript, including compaction boundaries, without copying runnable state."""
    copied: list[Message] = []
    ids: dict[str, str] = {}
    prompt = ""
    for old in messages:
        metadata = old.metadata or {}
        msg = Message(session_id=branch.session_id, role=old.role, content=old.content, created_at=old.created_at)
        if old.role == "user":
            if not prompt:
                prompt = msg.content
        elif old.role == "assistant":
            # The new attempt is only a historical receipt. Never clone run
            # directories, approvals, shell arguments, previews or trace files.
            msg.metadata = {k: metadata[k] for k in _REPLY_FIELDS if k in metadata}
            status = AttemptStatus(msg.metadata.get("status", "completed"))
            if status in (AttemptStatus.RUNNING, AttemptStatus.PENDING, AttemptStatus.WAITING_USER):
                raise ValueError("An earlier reply has no terminal status")
            msg.metadata["status"] = status.value
            msg.tool_trail = [
                {k: item[k] for k in _TRAIL_FIELDS if k in item}
                for item in old.tool_trail or [] if isinstance(item, dict)
            ]
            receipt = Attempt(
                session_id=branch.session_id, parent_attempt_id=branch.last_attempt_id,
                prompt=prompt, status=status, summary=msg.content if status == AttemptStatus.COMPLETED else None,
                created_at=msg.created_at, completed_at=msg.created_at,
                started_at=msg.metadata.get("started_at"),
            )
            store.create_attempt(receipt)
            msg.linked_attempt_id = branch.last_attempt_id = receipt.attempt_id
            prompt = ""
        elif old.role == "system" and metadata.get("type") == "compaction":
            msg.metadata = {
                k: metadata[k] for k in ("type", "tokens_before", "compacted_messages") if k in metadata
            }
            through = metadata.get("through")
            if through in ids:
                msg.metadata["through"] = ids[through]
            elif through:
                # A broken marker would hide the retained tail under positional replay.
                continue
        else:
            continue
        ids[old.message_id] = msg.message_id
        store.append_message(msg)
        copied.append(msg)
    return copied


def fork_session(service: SessionService, session_id: str, turn_id: str, title: str = "") -> Session:
    """Copy the prefix through a completed attempt or assistant message ID.

    A later turn may still be active. Only the chosen prefix is read into the
    new transcript. Search and event clients see a fully materialized session.
    """
    if not all(isinstance(key, str) and _SAFE_ID.fullmatch(key) for key in (session_id, turn_id)):
        raise ValueError("Invalid session or turn ID")
    store = service.store
    _check_path(store.base_dir, session_id, "session.json")
    _check_path(store.base_dir, session_id, "messages.jsonl")
    source = store.get_session(session_id)
    if source is None:
        raise LookupError("Session not found")
    if source.session_id != session_id:
        raise ValueError("Stored session ID does not match")
    _check_path(store.base_dir, session_id, "thread.jsonl")
    items = store.thread_log(session_id).read(strict=True) if store.thread_path(session_id).exists() else []
    completed = next((i for i in items if i.type == "turn_end" and i.turn_id == turn_id
                      and i.get("status") == "completed"), None)
    try:
        messages = _prefix(store, session_id, turn_id)
    except LookupError:
        if not completed or store.get_messages(session_id, limit=1):
            raise
        messages = []
    source_turn = (messages[-1].linked_attempt_id or messages[-1].message_id) if messages else turn_id
    config = {"forked_from_session_id": session_id, "forked_from_turn_id": source_turn}
    if source.config.get("attach_policy") in ("auto", "explicit"):
        config["attach_policy"] = source.config["attach_policy"]
    effort = ((messages[-1].metadata if messages else None) or {}).get("reasoning_effort", source.config.get("reasoning_effort"))
    if effort in ("", "none", "low", "medium", "high", "max"):
        config["reasoning_effort"] = effort
    branch = Session(title=title.strip() or f"{source.title or session_id} (fork)", owner=source.owner, config=config)

    # Stage a complete branch on the same filesystem. A write failure leaves
    # no visible half-session, and the source directory is never modified.
    with tempfile.TemporaryDirectory(prefix=".fork-", dir=store.base_dir) as stage:
        staged = SessionStore(Path(stage))
        staged.create_session(branch)
        copied = _copy_history(staged, branch, messages)
        # Copy the project as of the fork point. A later manual change in
        # the original session must never leak into the branch.
        marker = completed or next((i for i in items if i.type == "state" and i.turn_id == source_turn), None)
        if marker:
            states = [i.get("project") for i in items if i.seq <= marker.seq
                      and i.type == "state" and "project" in i.data]
            if states and states[-1]:
                staged.thread_log(branch.session_id).append("state", source_turn, project=states[-1])
        staged.update_session(branch)
        staged._session_dir(branch.session_id).rename(store._session_dir(branch.session_id))

    try:
        service._search_index.index_session(branch.session_id, branch.title)
        for msg in copied:
            service._search_index.index_message(branch.session_id, msg.role, msg.content)
    except Exception:
        store.delete_session(branch.session_id)
        try:
            service._search_index.remove_session(branch.session_id)
        except Exception:
            logger.warning("Could not roll back search index for fork %s", branch.session_id, exc_info=True)
        raise
    service.event_bus.emit(branch.session_id, "session.forked", {
        "session_id": branch.session_id, "source_session_id": session_id, "source_turn_id": source_turn,
    })
    return branch
