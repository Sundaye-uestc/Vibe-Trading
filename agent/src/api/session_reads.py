"""Render project attachment events from a recorded tool result."""
from __future__ import annotations

from typing import Any, Optional

from src.session.thread_display import project_change_from_tool_item


def _project_attached_frame_from_tool_result(event: Any) -> Optional[str]:
    """Build a project.attached SSE frame from a project_write result that changed the attach.

    Relaying from the stored result keeps the frame tied to the tool result;
    the thread page carries the same change as ``project_change`` so a
    reloaded chat rebuilds the line from history.
    """
    data = getattr(event, "data", None)
    if (
        not isinstance(data, dict)
        or getattr(event, "event_type", None) != "item.completed"
        or data.get("kind") != "tool.completed"
    ):
        return None
    item = data.get("item") if isinstance(data.get("item"), dict) else {}
    change = project_change_from_tool_item(item)
    if change is None:
        return None

    from src.session.events import SSEEvent

    frame = SSEEvent(
        event_type="project.attached",
        data={**change, "turn_id": item.get("turn_id")},
        session_id=getattr(event, "session_id", "") or "",
    )
    return frame.to_sse()
