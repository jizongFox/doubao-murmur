"""Transcript text helpers, free of GTK so the GPU server can use them too."""

from __future__ import annotations

import unicodedata


def join_text(left: str, right: str) -> str:
    """Join transcripts with a space unless a CJK character meets it."""
    if not left or not right:
        return left or right
    wide = ("W", "F")
    if (unicodedata.east_asian_width(left[-1]) in wide
            or unicodedata.east_asian_width(right[0]) in wide):
        return left + right
    return f"{left} {right}"
