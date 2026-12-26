"""Best-effort notifications for interactive chats on the local Mac."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys

logger = logging.getLogger(__name__)


def notify_analysis_completed(*, degraded: bool) -> None:
    if sys.platform == "darwin":
        asyncio.get_running_loop().run_in_executor(None, _show_notification, degraded)


def _show_notification(degraded: bool) -> None:
    # Both messages are fixed: conversation content never reaches AppleScript
    # or the user's lock screen.
    message = "分析已结束，部分结果可用" if degraded else "分析已完成"
    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e", f'display notification "{message}" with title "VibeTrading"'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("macOS completion notification could not be sent: %s", exc)
