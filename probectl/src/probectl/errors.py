"""probectl's exceptions. Each names the inventory entry it's about, and the holder where there is one."""

from __future__ import annotations


class BenchError(Exception):
    """Something about the bench or its inventory stops an operation."""


class NotFound(BenchError):
    """No inventory entry matches: an unknown name, or no board or probe with the spec and tags asked for."""


class NotPresent(BenchError):
    """The inventory names a probe (or port) that isn't on USB right now."""
