"""One native library probe shared by every report renderer."""

from __future__ import annotations

import logging
from threading import Lock
from typing import Any

_lock = Lock()
_WEASYPRINT_HTML: Any = None


def weasyprint_html():
    """Return the native PDF renderer or None, loading it at most once.

    Even an unsuccessful import can leave references to unloaded GLib data.
    A second import from a different feature used to crash macOS workers.
    Cache failures inside the same lock as successful imports.
    """
    global _WEASYPRINT_HTML
    with _lock:
        if _WEASYPRINT_HTML is None:
            try:
                from weasyprint import HTML
            except Exception as exc:
                _WEASYPRINT_HTML = False
                logging.getLogger(__name__).info("Using portable report rendering (%s)", type(exc).__name__)
            else:
                _WEASYPRINT_HTML = HTML
        return _WEASYPRINT_HTML or None
