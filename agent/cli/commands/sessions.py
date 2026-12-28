"""Interactive CLI session handoff for a pinned project."""
from __future__ import annotations

from cli.commands import common


def open_project_chat(session_id: str, project: str, max_iter: int) -> int:
    from cli.commands.execution import _pin_project
    from cli.main import _interactive_loop

    failure = _pin_project(session_id, project, json_mode=False, no_rich=True)
    if failure is not None:
        return common.EXIT_USAGE_ERROR
    return _interactive_loop(max_iter=max_iter, resume_session_id=session_id)
