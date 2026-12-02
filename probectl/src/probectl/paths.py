"""Where probectl keeps its files: the inventory database and the lease lock directory."""

from __future__ import annotations

import os
from pathlib import Path


def db_path() -> Path:
    """Return the inventory's path: `$PROBECTL_DB`, else `$XDG_DATA_HOME/probectl/bench.db`."""
    explicit = os.environ.get("PROBECTL_DB")
    if explicit:
        return Path(explicit)
    xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(xdg) / "probectl" / "bench.db"


def state_dir() -> Path:
    """Return probectl's state directory: `$PROBECTL_STATE_DIR`, else `$XDG_STATE_HOME/probectl`."""
    explicit = os.environ.get("PROBECTL_STATE_DIR")
    if explicit:
        return Path(explicit)
    xdg = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(xdg) / "probectl"


def lock_dir() -> Path:
    """Return the directory lease lock files live in, one subdirectory per namespace."""
    return state_dir() / "locks"
