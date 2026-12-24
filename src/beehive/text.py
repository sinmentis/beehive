"""Text from outside (feeds, web pages, model replies) made safe to store and render."""
from __future__ import annotations


def replace_lone_surrogates(text: str) -> str:
    """`text` with every half of a broken surrogate pair replaced by U+FFFD.

    JSON may spell half an emoji ("\\ud83d", a title cut in the middle of one) and Python decodes
    it without complaint, but such a string cannot be encoded: SQLite refuses to store it and a
    page holding it cannot be sent. Valid text is returned unchanged."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return text


def replace_lone_surrogates_in(value: object) -> object:
    """The same for every string in a decoded JSON value, dict keys included."""
    if isinstance(value, str):
        return replace_lone_surrogates(value)
    if isinstance(value, dict):
        return {
            replace_lone_surrogates_in(key): replace_lone_surrogates_in(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [replace_lone_surrogates_in(item) for item in value]
    return value
