"""Durable FIFO for corrections, adapted from upstream v0.1.21 for messages.jsonl."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, replace
import threading
import time
from pathlib import Path
from uuid import uuid4

from src.session.store import SessionStore

logger = logging.getLogger(__name__)
MAX_PENDING_INPUTS = 20
PENDING_INPUTS_FILENAME = "pending_inputs.json"


class PendingInputLimitError(RuntimeError):
    """The session already has the maximum number of waiting messages."""


@dataclass(frozen=True)
class PendingInput:
    input_id: str
    content: str
    queued_at: float
    queued_during: str | None
    include_shell_tools: bool
    reasoning_effort: str | None = None
    notify_on_completion: bool = False
    claimed_by: str | None = None

    def can_join(self, shell_tools: bool, effort: str | None) -> bool:
        return ((not shell_tools or self.include_shell_tools)
                and (self.reasoning_effort is None or self.reasoning_effort == (effort or "")))

    def public(self) -> dict:
        return dict(input_id=self.input_id, content=self.content, queued_at=self.queued_at,
                    queued_during=self.queued_during, status="delivering" if self.claimed_by else "queued")


class PendingInputQueue:
    """Persist a claim before appending its uniquely identified transcript entry.

    Only the session service starts turns. A worker may claim an input while
    the API accepts another, so each read/modify/write is serialized.
    """

    def __init__(self, store: SessionStore) -> None:
        self.store = store
        self._lock = threading.RLock()
        self._nonempty = {p.parent.name for p in store.base_dir.glob(f"*/{PENDING_INPUTS_FILENAME}")}
        for sid in self.sessions():
            try:
                self.reconcile(sid)
            except OSError:
                logger.exception("Could not reconcile queued inputs for %s", sid)

    def sessions(self) -> set[str]:
        with self._lock:
            return self._nonempty.copy()

    def _path(self, sid: str) -> Path:
        return self.store.base_dir / sid / PENDING_INPUTS_FILENAME

    def list(self, sid: str) -> list[PendingInput]:
        with self._lock:
            if sid not in self._nonempty:
                return []
            try:
                data = json.loads(self._path(sid).read_text(encoding="utf-8"))
                if data["schema_version"] != 1 or not isinstance(data["inputs"], list):
                    raise ValueError("invalid input queue")
                items = [PendingInput(**item) for item in data["inputs"]]
                if any(type(item.include_shell_tools) is not bool or not isinstance(item.content, str)
                       or not isinstance(item.input_id, str) for item in items):
                    raise ValueError("invalid queued input")
                return items
            except FileNotFoundError:
                self._nonempty.discard(sid)
                return []
            except (KeyError, TypeError, ValueError) as exc:
                # Do not overwrite a damaged queue on the next send.
                raise OSError("Unreadable session input queue") from exc

    def waiting(self, sid: str) -> list[PendingInput]:
        return self.list(sid)

    def public_items(self, sid: str) -> list[dict]:
        return [item.public() for item in self.list(sid)]

    def _write(self, sid: str, items: list[PendingInput]) -> None:
        if not items:
            self._path(sid).unlink(missing_ok=True)
            self._nonempty.discard(sid)
            return
        self.store._write_json(self._path(sid), {"schema_version": 1, "inputs": [asdict(i) for i in items]})
        self._nonempty.add(sid)

    def add(self, sid: str, content: str, *, queued_during: str | None, include_shell_tools: bool,
            reasoning_effort: str | None = None, notify_on_completion: bool = False) -> tuple[PendingInput, int]:
        with self._lock:
            items = self.list(sid)
            if len(items) >= MAX_PENDING_INPUTS:
                raise PendingInputLimitError(f"At most {MAX_PENDING_INPUTS} messages may be queued per session")
            item = PendingInput(uuid4().hex[:12], content, time.time(), queued_during,
                                include_shell_tools, reasoning_effort, notify_on_completion)
            self._write(sid, [*items, item])
            return item, len(items) + 1

    def claim_next(self, sid: str, attempt_id: str, *, shell_tools: bool = False,
                   effort: str | None = None, new_turn: bool = False) -> PendingInput | None:
        with self._lock:
            items = self.list(sid)
            if not items or items[0].claimed_by:
                return None
            head = items[0]
            if not new_turn and not head.can_join(shell_tools, effort):
                return None
            claimed = replace(head, claimed_by=attempt_id)
            self._write(sid, [claimed, *items[1:]])
            return claimed

    def discard(self, sid: str, input_id: str, *, claim: str | None = None) -> PendingInput | None:
        with self._lock:
            items = self.list(sid)
            for i, item in enumerate(items):
                if item.input_id == input_id and item.claimed_by == claim:
                    self._write(sid, items[:i] + items[i + 1:])
                    return item
        return None

    def reconcile(self, sid: str) -> None:
        """Use the committed message ID receipt, never the prompt text."""
        with self._lock:
            items = self.list(sid)
            if not any(item.claimed_by for item in items):
                return
            committed = {m.metadata.get("input_id") for m in self.store.get_messages(sid, limit=None)
                         if m.role == "user" and isinstance(m.metadata, dict)}
            self._write(sid, [replace(item, claimed_by=None) for item in items
                              if item.input_id not in committed])
