"""Validation shared by session creation and model changes."""
from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

from fastapi import HTTPException


async def _validated_model_selection(raw: Any):
    """Validate a caller-written selection off the event loop, or raise 400."""
    from src.providers.selection import ModelSelectionError, validate_model_selection

    try:
        selection, _config = await asyncio.to_thread(validate_model_selection, raw)
    except ModelSelectionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return selection


async def _validated_session_config(config: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Hold a model selection written at creation to the same rules as PUT.

    ``attach_policy`` (``auto`` or ``explicit``) says whether the first research
    save attaches the session to a project; a creator that sends none gets
    ``explicit``.
    """
    from src.projects.session import ATTACH_POLICIES
    from src.providers.selection import SESSION_CONFIG_KEY

    if config and "attach_policy" in config and (not isinstance(config["attach_policy"], str) or config["attach_policy"] not in ATTACH_POLICIES):
        raise HTTPException(status_code=422, detail=f"attach_policy must be one of {', '.join(ATTACH_POLICIES)}")
    if not config or SESSION_CONFIG_KEY not in config:
        return config
    checked = {key: value for key, value in config.items() if key != SESSION_CONFIG_KEY}
    if config[SESSION_CONFIG_KEY] is not None:
        selection = await _validated_model_selection(config[SESSION_CONFIG_KEY])
        checked[SESSION_CONFIG_KEY] = selection.to_dict()
    return checked
