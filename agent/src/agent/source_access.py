"""Track retrieval of links in this turn separately from supporting searches."""

from __future__ import annotations

import re

_URL = re.compile(r"""https?://[^\s<>"'`，。！？；、（）【】「」]+""", re.I)
# Only explicit assertions at a clause boundary conflict with a failed
# read. Hypothetical and negative remarks must remain possible.
_CLAIMED_READ = re.compile(
    r"(?:^|[。！？；，,;:：]|(?<=\.)\s+)\s*(?:[-#>]\s*)*"
    r"(?P<assertion>(?:我|我们)(?:已(?:经)?|刚刚|刚)?(?:成功)?"
    r"(?:读完|读到|看完|阅读|查看)(?:了|过)?(?:你(?:发来|提供)?的)?(?:这篇|这条|该|原文|全文|链接)"
    r"|(?:这篇|该篇?|你(?:发来|提供)的)(?:报道|文章|原文)(?:中)?(?:明确)?(?:指出|提到|披露|声称|写道)"
    r"|(?:I|we)(?:'ve| have)? (?:just |successfully )?(?:read|reviewed) (?:the |your |this )(?:linked |original )?(?:article|link|page)\b)",
    re.I | re.M,
)


def without_urls(prompt: str) -> str:
    """Ignore path segments such as /file/ when classifying a request."""
    # Keep adjacent CJK instructions even when there is no word separator.
    return _URL.sub(lambda m: re.sub(r"[\x21-\x7e]+", " ", m[0]), prompt)


def _key(url: str) -> str:
    return url.strip().rstrip(".,;:!?)]").partition("#")[0]


class RequestedPages:
    """A failed extra source must not make the requested article appear inaccessible."""

    def __init__(self, prompt: str):
        self._requested: set[str] = set()
        self._read: set[str] = set()
        self._failed: dict[str, str] = {}
        self._zh = False
        self.add_request(prompt)

    def add_request(self, prompt: str) -> None:
        """Track additional user links without clearing prior access failures."""
        self._requested.update(_key(match[0]) for match in _URL.finditer(prompt))
        self._zh = self._zh or bool(re.search(r"[\u3400-\u9fff]", prompt))

    def record(self, url: str, payload: dict, success: bool) -> None:
        key = _key(url)
        if not key:
            return
        if key not in self._requested:
            # A Chinese question may follow an ASCII URL without a space.
            # Match only that boundary, never another path or query prefix.
            matches = [target for target in self._requested if target.startswith(key)
                       and re.fullmatch(r"[\u3400-\u9fff]+", target[len(key):])]
            if len(matches) != 1:
                return
            key = matches[0]
        body = payload.get("content")
        if success and isinstance(body, str) and body.strip():
            self._read.add(key)
            self._failed.pop(key, None)
        elif key not in self._read:
            self._failed[key] = str(payload.get("error_code") or "unavailable")

    @property
    def has_read(self) -> bool:
        return bool(self._read)

    def limitation(self) -> str:
        if not self._failed:
            return ""
        some = len(self._failed) < len(self._requested)
        verification = "verification_required" in self._failed.values()
        if self._zh:
            subject = "部分链接" if some else "你提供的链接"
            reason = "需要完成访问验证，" if verification else "暂时无法访问，"
            return f"{subject}{reason}未能读取正文。请贴出原文或发一张正文截图，方便核对具体说法。"
        subject = "Some of the requested pages" if some else "The requested content"
        reason = " The site requires verification." if verification else ""
        return f"{subject} could not be read.{reason} Please paste the text or share a screenshot."

    def conflict(self, content: str) -> dict | None:
        if not self._failed or len(self._requested) != 1:
            return None
        match = _CLAIMED_READ.search(content.replace("**", ""))
        if not match:
            return None
        return {
            "code": "requested_page_unavailable",
            "claim": match["assertion"],
            "message": "The requested page did not return its body. Explain the access limitation. "
                       "Do not attribute claims from other sources to that page.",
        }
