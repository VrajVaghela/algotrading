"""Lightweight text sanitization for user-provided strings."""

from __future__ import annotations

import html
import re

_TAG_RE = re.compile(r"<[^>]*>")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def sanitize_text(value: str | None, max_len: int = 500) -> str:
    """Strip tags/control chars and truncate. Safe for JSON storage and UI text."""
    text = _CTRL_RE.sub("", str(value or ""))
    text = _TAG_RE.sub("", text)
    text = html.unescape(text).strip()
    if len(text) > max_len:
        text = text[:max_len]
    return text
