"""An API request, and the error an API route raises."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from probectl.locks import Holder


class ApiError(Exception):
    """An API request failed: the HTTP status to answer with, the message, and who holds a busy port."""

    def __init__(self, status: int, message: str, holder: Holder | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.holder = holder


@dataclass
class Request:
    """One API request: its path's parameters, its query string, and its JSON body (None for a GET)."""

    method: str
    path: str
    params: dict[str, str] = field(default_factory=dict)
    query: dict[str, str] = field(default_factory=dict)
    body: Any = None

    def field(self, name: str, kind: type, *, default: Any = ..., optional: bool = False) -> Any:
        """Return the body's `name`, checked to be a `kind` (or None, when `optional`).

        Raises `ApiError` (400) if the body isn't an object, or the field is missing without a default or has
        another type.
        """
        if not isinstance(self.body, dict):
            raise ApiError(400, "the body must be a JSON object")
        if name not in self.body or (self.body[name] is None and optional):
            if default is ...:
                raise ApiError(400, f"missing field {name!r}")
            return default
        value = self.body[name]
        if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
            raise ApiError(400, f"field {name!r} must be a {kind.__name__}")
        return value
