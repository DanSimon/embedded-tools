"""Small helpers for running git."""

from __future__ import annotations

import subprocess
from pathlib import Path


def git(cwd: Path, *args: str) -> str | None:
    """Run git in `cwd` and return its stripped stdout, or None if it fails or git is missing."""
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def git_raw(cwd: Path, *args: str) -> str | None:
    """Like `git`, but returns stdout unstripped (for porcelain output, where whitespace matters)."""
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    except OSError:
        return None
    return proc.stdout if proc.returncode == 0 else None
