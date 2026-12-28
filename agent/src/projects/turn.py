"""Bind a research project for a single Web or CLI turn."""

from __future__ import annotations

from contextlib import contextmanager

from src.projects import prompt, shared
from src.projects.session import SessionProject, attach_policy, bind, session_state_project, unbind


@contextmanager
def project_turn(store, session_id, turn_id, history, *, publish=None, closed=None):
    """Scope changes to the host session and seal late tool writes at turn end."""
    if not session_id:
        yield history
        return
    attached = session_state_project(session_id, store.base_dir)
    project = SessionProject(session_id, turn_id, state=attached, policy=attach_policy(session_id, store.base_dir))
    token = bind(project)
    try:
        if project.attached:
            projects = shared.get_store()
            note = prompt.system_block(projects, project) + "\n" + prompt.state_block(projects, project, compacted=True)
            if note.strip():
                history = [*(history or []), {"role": "user", "content": note.strip()}]
        yield history
    finally:
        unbind(token)
        project.seal()
        if (attached or project.changed) and not (closed and closed()):
            value = project.state()
            store.thread_log(session_id).append("state", turn_id, project=value)
            if publish and project.changed:
                publish(session_id, "session.project", {"session_id": session_id, "project": value})
