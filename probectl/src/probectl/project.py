"""Working out which project a client is: `--project`, `$PROBECTL_PROJECT`, or the nearest project file."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any


def _from_file(path: Path) -> str | None:
    try:
        data: dict[str, Any] = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return None
    if path.name == "pyproject.toml":
        section = data.get("tool", {}).get("probectl", {})
    else:
        section = data.get("package", {}).get("metadata", {}).get("probectl", {})
    value = section.get("project") if isinstance(section, dict) else None
    return value if isinstance(value, str) and value else None


def find_project(explicit: str | None = None, start: Path | None = None) -> str | None:
    """Return the client's project name, or None if nothing names one.

    In order: `explicit`, `$PROBECTL_PROJECT`, then walking up from `start` (default the current directory),
    `[tool.probectl] project` in a `pyproject.toml` or `[package.metadata.probectl] project` in a `Cargo.toml`.
    """
    if explicit:
        return explicit
    env = os.environ.get("PROBECTL_PROJECT")
    if env:
        return env
    here = (start or Path.cwd()).resolve()
    for directory in (here, *here.parents):
        for name in ("pyproject.toml", "Cargo.toml"):
            candidate = directory / name
            if candidate.is_file():
                found = _from_file(candidate)
                if found:
                    return found
    return None
