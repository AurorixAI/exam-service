"""UZ-P0 С10: the header ``X-Algo-Message: 1`` of an error answer whose text was written by us for a person.

The screen tells «our text» from a phrase of the framework by this header, not by looking for letters in the body.  For P0 the mark is the same one the screen used before: the text a person
will read has Cyrillic letters in it (English texts - the framework's and the few technical ones of ours - get no header, so nothing on the screen changes); the rule for Uzbek is added in P1 - HERE, in one place.
The body of the answer is never changed.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional

HEADER = "X-Algo-Message"
VALUE = "1"
_CYRILLIC = re.compile("[А-Яа-яЁё]")


def _text_of(detail: Any) -> str:
    """The text a person reads: a string as it is, ``message`` of a dict (else all its strings), the strings of a list."""
    if isinstance(detail, str):
        return detail
    if isinstance(detail, Mapping):
        if isinstance(detail.get("message"), str):
            return detail["message"]
        return " ".join(_text_of(v) for v in detail.values())
    if isinstance(detail, (list, tuple)):
        return " ".join(_text_of(v) for v in detail)
    return ""


def is_ours(detail: Any) -> bool:
    """The error text is written by us for the person (P0: it has Cyrillic letters)."""
    return bool(_CYRILLIC.search(_text_of(detail)))


def with_mark(headers: Optional[Mapping[str, str]], detail: Any) -> dict:
    """``headers`` plus the mark when the text is ours."""
    out = dict(headers or {})
    if is_ours(detail):
        out[HEADER] = VALUE
    return out
