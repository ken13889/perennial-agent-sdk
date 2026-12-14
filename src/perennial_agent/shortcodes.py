"""Short per-conversation codes for records the model names (``aaa``, ``aab``, ...).

A UUID costs tokens, is easy to mistype and is read aloud character by character. A
record keeps its UUID for storage; within its conversation it is also named by a code
of lowercase letters. Codes are handed out in order: ``aaa`` .. ``zzz`` (17,576), then
``aaaa`` .. ``zzzz`` and so on, so a code is never reused within a conversation.
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import ColumnElement, func

FIRST = "aaa"
PATTERN = re.compile(r"^[a-z]{3,12}$")


def next_code(last: str | None) -> str:
    """The code after ``last`` (``aaa`` when there is none)."""
    if not last:
        return FIRST
    letters = list(last)
    for index in range(len(letters) - 1, -1, -1):
        if letters[index] != "z":
            letters[index] = chr(ord(letters[index]) + 1)
            return "".join(letters)
        letters[index] = "a"
    return "a" * (len(last) + 1)


def newest_first(column: ColumnElement[str]) -> list[ColumnElement[Any]]:
    """ORDER BY terms that put the newest code first (longer codes are newer)."""
    return [func.length(column).desc(), column.desc()]


def normalized(value: object) -> str | None:
    """A code as the model wrote it (any case, spaces around), or None if it is not one."""
    if not isinstance(value, str):
        return None
    code = value.strip().lower()
    return code if PATTERN.match(code) else None
