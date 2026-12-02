"""Which platforms probectl and pytest-hwi run on: POSIX systems with `flock` (Linux; macOS untested), not Windows."""

from __future__ import annotations

import sys


def unsupported(tool: str) -> str | None:
    """Say why `tool` can't run on this platform, or return None where it can.

    Leases are `flock`ed files, so a platform without `fcntl` (Windows) has none, and nothing that takes them runs.
    """
    try:
        import fcntl  # noqa: F401
    except ImportError:
        return f"{tool} isn't supported on this platform ({sys.platform}): it needs POSIX file locks (Linux or macOS)"
    return None
