"""Validate external inputs before passing them to the controller."""

from typing import TypeVar

T = TypeVar("T")


def require_type(value: object, expected: type[T], message: str) -> T:
    """Return a checked value or report a CLI input error without echoing its contents."""
    if isinstance(value, expected):
        return value
    raise ValueError(message)
