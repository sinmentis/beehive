"""Keeps fetched text inside its own block of a prompt.

Ranking, comment, rewrite and deep-read prompts put fetched text inside <tag>...</tag> blocks and
separate their own sections with "=== NAME ===" lines. Fetched text can hold copies of both, so it
could end its block early and continue as what looks like our own instructions.
"""
from __future__ import annotations

import re

_SECTION_MARKER_RE = re.compile(r"={3,}")


def contain(text: str) -> str:
    """Escapes '<' and '>' and breaks up section markers in untrusted text before it goes inside a
    tagged block. '&' stays as it is, unlike in research/prompt_blocks: titles, prices and URLs are
    full of it, these prompts ask for text the reader sees, and a model may copy "&amp;" into it."""
    escaped = text.replace("<", "&lt;").replace(">", "&gt;")
    return _SECTION_MARKER_RE.sub(lambda match: " ".join(match.group()), escaped)
