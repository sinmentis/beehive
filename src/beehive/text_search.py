"""How the reader's searches compare text: without regard to case or accents, so "maori" finds
"MĀORI". SQLite's LIKE ignores case for ASCII letters only and reads `%` and `_` as wildcards, so
the database searches use `contains` as the SQL function `search_contains` (see db/connection.py)."""

from __future__ import annotations

import re
import unicodedata

# Latin, Greek and Cyrillic accents. Not every combining mark: か and が are different letters.
_ACCENTS = re.compile("[\u0300-\u036f]+")
# Anything beyond ASCII, typographic punctuation and Chinese characters. Without one of these a
# lower-case text is already folded, which spares the slow path on most stories.
_NEEDS_FOLDING = re.compile("[^\x00-\x7f\u2012-\u2016\u2018-\u2023\u3001-\u301f\u4e00-\u9fff]")
_CHINESE = re.compile("[\u4e00-\u9fff]+")


def fold(text: str) -> str:
    """`text` as searches compare it. Two texts that differ only in case, accents or compatibility
    forms (such as full-width letters) fold to the same string."""
    if text.isascii():
        return text.lower()
    # In half of all web text, and nothing else in it needs the slow path.
    text = text.replace("\xa0", " ").replace("\u2026", "...")
    if _NEEDS_FOLDING.search(text) is None:
        return text.lower()
    folded = unicodedata.normalize("NFKD", text).casefold()
    return unicodedata.normalize("NFC", _ACCENTS.sub("", folded))


def is_chinese(folded_term: str) -> bool:
    """Whether a folded term has nothing but Chinese characters, which no case, accent or everyday
    variant can hide: the text holds exactly these characters or it does not match."""
    return _CHINESE.fullmatch(folded_term) is not None


def contains(text: str | None, folded_term: str) -> bool:
    """Whether `text` contains a search term that went through `fold`."""
    return text is not None and folded_term in fold(text)
