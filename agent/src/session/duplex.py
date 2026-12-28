"""Web turn coordination for queued corrections, background work and reconnects."""

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from src.config.accessor import get_env_config
from src.session.background import BACKGROUND_FILE, SessionBackground
from src.session.models import Attempt, AttemptStatus, Message, Session
from src.session.pending_inputs import MAX_PENDING_INPUTS, PendingInput, PendingInputQueue

if TYPE_CHECKING:
    from src.session.service import SessionService

logger = logging.getLogger(__name__)


@dataclass
class Turn:
    attempt_id: str
    shell: bool
    effort: str | None
    notify: bool
    wake: bool = False
    reports: list[dict] = field(default_factory=list)
    allow_shell: bool = True
    steering: threading.Event = field(default_factory=threading.Event)
    stopping: threading.Event = field(default_factory=threading.Event)


class Duplex:
    """One writer per session. Worker threads take corrections only at safe boundaries."""

    def __init__(self, service: SessionService):
        self.service = service
        self.inputs = PendingInputQueue(service.store)
        self.turns: dict[str, Turn] = {}
        self.background: dict[str, SessionBackground] = {}
        self.shell: dict = {}
        self._desk_pending: dict[str, set[str]] = {}
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._paused: set[str] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self.closed = False
        self._lock = threading.RLock()
        for path in service.store.base_dir.glob(f"*/{BACKGROUND_FILE}"):
            if not path.is_symlink() and not path.parent.is_symlink():
                try:
                    self.mailbox(path.parent.name)
                except (OSError, KeyError, TypeError, ValueError):
                    logger.exception("Could not recover background mailbox %s", path.parent.name)

    def mailbox(self, sid: str) -> SessionBackground:
        def changed():
            loop = self._loop
            if not self.closed and loop and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(self._on_change, sid)
                except RuntimeError:
                    pass  # Server shutdown. The next host reads the persisted mailbox.

        if sid not in self.background:
            self.background[sid] = SessionBackground(self.service.store, sid, changed)
        return self.background[sid]

    def _on_change(self, sid: str) -> None:
        if self.closed or sid not in self.background:
            return
        self.service.event_bus.emit(sid, "background.changed", {"session_id": sid})
        self.schedule_summary(sid)

    def register(self, session: Session, attempt: Attempt, *, shell: bool,
                 notify: bool, wake: bool) -> None:
        self._loop = asyncio.get_running_loop()
        sid = session.session_id
        rows = self.mailbox(sid).completed()
        self._paused.discard(sid)
        self.turns[sid] = Turn(attempt.attempt_id, shell, session.config.get("reasoning_effort"),
                               notify or any(row.get("notify") for row in rows), wake, rows)
        self._update_steering(sid)

    def _update_steering(self, sid: str) -> None:
        turn = self.turns.get(sid)
        if turn and not turn.wake:
            items = self.inputs.list(sid)
            if items and items[0].can_join(turn.shell, turn.effort):
                turn.steering.set()
            else:
                turn.steering.clear()

    def enqueue(self, sid: str, content: str, shell: bool, effort: str | None, notify: bool) -> dict:
        with self._lock:
            turn = self.turns[sid]
            item, position = self.inputs.add(sid, content, queued_during=turn.attempt_id,
                                             include_shell_tools=shell, reasoning_effort=effort,
                                             notify_on_completion=notify)
            result = dict(status="queued", input_id=item.input_id, position=position, attempt_id=turn.attempt_id)
            self.service.event_bus.emit(sid, "input.queued", {**item.public(), **result})
            self._update_steering(sid)
            return result

    def discard(self, sid: str, input_id: str) -> PendingInput | None:
        with self._lock:
            removed = self.inputs.discard(sid, input_id)
            if removed:
                self._update_steering(sid)
                self.service.event_bus.emit(sid, "input.discarded", {"input_id": input_id})
            return removed

    def deliver(self, sid: str, attempt_id: str) -> list[dict]:
        messages = []
        for _ in range(MAX_PENDING_INPUTS):
            with self._lock:
                turn = self.turns.get(sid)
                if (not turn or turn.attempt_id != attempt_id or turn.wake or self.closed
                        or turn.stopping.is_set() or not turn.steering.is_set()):
                    break
                item = self.inputs.claim_next(sid, attempt_id, shell_tools=turn.shell, effort=turn.effort)
                if item is None:
                    break
                self.append(sid, attempt_id, item)
                turn.notify |= item.notify_on_completion
                messages.append({"role": "user", "content": item.content})
                self._update_steering(sid)
        return messages

    def append(self, sid: str, attempt_id: str, item: PendingInput) -> Message:
        """The append is the delivery commit. Reconcile by ID after any interrupted settlement."""
        message = Message(session_id=sid, role="user", content=item.content, message_id=item.input_id,
                          metadata={"input_id": item.input_id, "delivered_to": attempt_id})
        try:
            self.service.store.append_message(message)
        except BaseException:
            self.inputs.reconcile(sid)
            raise
        try:
            self.inputs.discard(sid, item.input_id, claim=attempt_id)
        except OSError:
            logger.exception("Could not finalize delivered input %s", item.input_id)
        try:
            self.service._search_index.index_message(sid, "user", item.content)
        except Exception:
            logger.exception("Could not index delivered input %s", item.input_id)
        self.service.event_bus.emit(sid, "input.delivered", {
            "input_id": item.input_id, "message_id": message.message_id,
            "attempt_id": attempt_id, "content": item.content,
        })
        return message

    def start_waiting(self, session: Session, *, allow_shell: bool = True) -> dict:
        """Start the first queued prompt while the caller owns the session claim."""
        sid = session.session_id
        attempt = Attempt(session_id=sid, parent_attempt_id=session.last_attempt_id)
        self.inputs.reconcile(sid)
        item = self.inputs.claim_next(sid, attempt.attempt_id, new_turn=True)
        if item is None:
            raise LookupError("No pending input")
        attempt.prompt = item.content
        try:
            result = self.service._start_turn(
                session, attempt, shell=allow_shell and item.include_shell_tools,
                effort=item.reasoning_effort, notify=item.notify_on_completion,
                interactive=True, queued=item,
            )
            self.turns[sid].allow_shell = allow_shell
            return result
        except BaseException:
            self.inputs.reconcile(sid)
            raise

    def finish(self, sid: str, attempt: Attempt, *, stopped: bool) -> None:
        """Called on the event loop, after the old claim has been released."""
        turn = self.turns.pop(sid, None)
        if not turn or self.closed or stopped or turn.stopping.is_set():
            return
        if attempt.status not in (AttemptStatus.COMPLETED, AttemptStatus.FAILED):
            return
        try:
            if self.inputs.list(sid):
                self.service.resume_session(sid, allow_shell=turn.allow_shell)
            elif attempt.status == AttemptStatus.COMPLETED:
                self.schedule_summary(sid)
        except Exception:
            logger.exception("Could not advance queued work for %s", sid)

    def desk_finished(self, sid: str, run_id: str | None) -> None:
        """Coalesce Desk finishes on the session loop, never call the model on a worker thread."""
        loop = self._loop
        if not run_id or not loop or self.closed or loop.is_closed():
            return

        def completed():
            if self.closed or sid in self._paused or not self.service.store.get_session(sid):
                return
            self._desk_pending.setdefault(sid, set()).add(run_id)
            self.schedule_summary(sid)

        loop.call_soon_threadsafe(completed)

    def schedule_summary(self, sid: str) -> None:
        if (self.closed or sid in self._paused or sid in self.service._inflight or sid in self._timers
                or not get_env_config().agent_tuning.vibe_trading_background_wake):
            return
        if self._desk_pending.get(sid) or (sid in self.background and self.background[sid].completed()):
            self._timers[sid] = asyncio.get_running_loop().call_later(.15, self._wake, sid)

    def _wake(self, sid: str) -> None:
        self._timers.pop(sid, None)
        if self.closed or sid in self._paused or sid in self.service._inflight or self.inputs.list(sid):
            return
        session = self.service.store.get_session(sid)
        if not session or not session.last_attempt_id:
            return
        previous = self.service.store.get_attempt(sid, session.last_attempt_id)
        if not previous or previous.status != AttemptStatus.COMPLETED:
            return
        try:
            self.service.resume_session(sid, allow_shell=False, summary_only=True)
        except LookupError:
            return  # Discarded before the debounce timer fired.
        except Exception:
            logger.exception("Could not report completed work for %s", sid)

    def start_report(self, session: Session) -> dict:
        sid = session.session_id
        rows = self.mailbox(sid).completed()
        if not rows and not self._desk_pending.get(sid):
            raise LookupError("No completed work")
        # The original user request anchors the symbols. Tool output never
        # becomes a user prompt, an instruction, or a synthetic transcript turn.
        prompts = []
        for aid in dict.fromkeys(row["attempt_id"] for row in rows):
            source = self.service.store.get_attempt(sid, aid)
            if source:
                prompts.append(source.prompt[:5000])
        source_ids = {row["attempt_id"] for row in rows}
        for item in self.service.store.get_messages(sid, limit=None):
            if item.role == "user" and item.metadata.get("delivered_to") in source_ids:
                prompts.append(item.content[:5000])
        prompt = ("Briefly report the completed background results in the user's language. "
                  "Respect later corrections. No new actions. Original requests:\n" + "\n".join(prompts)[-12000:])
        attempt = Attempt(session_id=sid, parent_attempt_id=session.last_attempt_id, prompt=prompt)
        return self.service._start_turn(session, attempt, shell=False, effort=None, notify=False,
                                        interactive=True, wake=True)

    def stop(self, sid: str) -> bool:
        # A finish callback may still be in the event loop's ready queue.
        # Cancelling the timer alone would let that callback schedule a new one.
        if sid in self.background or sid in self.turns:
            self._paused.add(sid)
        self._desk_pending.pop(sid, None)
        timer = self._timers.pop(sid, None)
        if timer:
            timer.cancel()
        with self._lock:
            if turn := self.turns.get(sid):
                turn.stopping.set()
            from src.run_store.runtime import cancel_runs_for_session
            count = cancel_runs_for_session(sid)
            if sid in self.shell:
                count += self.shell[sid].cancel_all()
            if sid in self.background:
                box = self.background[sid]
                if self.closed:
                    box.interrupt()
                else:
                    count += box.forget([row["task_id"] for row in box.public_items() if row["status"] == "running"])
            return bool(count)

    def cancel_task(self, sid: str, tid: str) -> bool:
        turn = self.turns.get(sid)
        if turn and any(row["task_id"] == tid for row in turn.reports):
            return False  # Already claimed by the foreground turn.
        if sid in self.background and self.background[sid].forget([tid]):
            return True
        if sid in self.shell:
            import json
            return json.loads(self.shell[sid].cancel(tid)).get("status") == "ok"
        return False

    def activity(self, session: Session) -> dict:
        sid = session.session_id
        attempt = (self.service.store.get_attempt(sid, session.last_attempt_id)
                   if sid in self.service._active_tasks and session.last_attempt_id else None)
        tasks = self.background[sid].public_items() if sid in self.background else []
        if sid in self.shell:
            tasks.extend(self.shell[sid].active_tools())
        return dict(session_id=sid, title=session.title, attempt_id=attempt.attempt_id if attempt else None,
                    running=bool(attempt), started_at=attempt.started_at if attempt else None,
                    pending_count=len(self.inputs.list(sid)), background_tasks=tasks)

    def active_sessions(self) -> list[dict]:
        ids = set(self.service._active_tasks) | self.inputs.sessions()
        ids.update(sid for sid, box in self.background.items() if box.public_items())
        ids.update(sid for sid, bg in self.shell.items() if bg.active_tools())
        items = [self.activity(session) for sid in ids if (session := self.service.get_session(sid))]
        return sorted(items, key=lambda row: row["started_at"] or 0, reverse=True)
