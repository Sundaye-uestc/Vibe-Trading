"""Use one reader clock for research prompts and relative-date checks."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.config.accessor import get_env_config

logger = logging.getLogger(__name__)


def user_time(instant: datetime) -> datetime:
    """Convert an instant to the configured IANA zone, defaulting to the host."""
    configured = get_env_config().agent_tuning.vibe_trading_user_timezone.strip()
    if configured:
        try:
            return instant.astimezone(ZoneInfo(configured))
        except (ZoneInfoNotFoundError, ValueError, OSError):
            logger.warning("Invalid VIBE_TRADING_USER_TIMEZONE, using local time")
    return instant.astimezone()


def research_clock(instant: datetime) -> str:
    """Keep the offset explicit even for ambiguous local abbreviations like CST."""
    local = user_time(instant)
    zone = getattr(local.tzinfo, "key", None) or local.tzname() or "local"
    offset = local.strftime("%z")
    return (
        f"{instant.astimezone(timezone.utc):%A, %B %d, %Y %H:%M UTC}.\n"
        f"User time: {local:%Y-%m-%d %H:%M} in {zone} (UTC{offset[:3]}:{offset[3:]}). "
        "Resolve relative dates on the user's clock unless another zone is specified. "
        "Convert offset-aware intraday times to the user's zone and name it. "
        "Include exchange time when session boundaries matter. "
        "Daily bars are exchange session dates. Never shift them across time zones."
    )
