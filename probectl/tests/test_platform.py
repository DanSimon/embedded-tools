"""Tests for platform support: without `fcntl` (as on Windows) probectl still imports, but its CLI and its locks
refuse with a clear message; and a lock file this user can't open names the cause."""

from __future__ import annotations

import os
import sys

import pytest

from conftest import Cli
from probectl import BenchError, Locks
from probectl.support import unsupported


@pytest.fixture
def no_fcntl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `import fcntl` fail, as it does on Windows."""
    monkeypatch.setitem(sys.modules, "fcntl", None)


def test_supported_here() -> None:
    assert unsupported("probectl") is None


@pytest.mark.usefixtures("no_fcntl")
def test_unsupported_without_fcntl() -> None:
    reason = unsupported("probectl")
    assert reason is not None
    assert reason.startswith(f"probectl isn't supported on this platform ({sys.platform})")
    assert "Linux or macOS" in reason


@pytest.mark.usefixtures("no_fcntl")
def test_cli_refuses_without_fcntl(cli: Cli) -> None:
    code, out, err = cli("status")
    assert code == 1
    assert out == ""
    assert err.startswith(f"probectl isn't supported on this platform ({sys.platform})")


@pytest.mark.usefixtures("no_fcntl")
def test_locks_refuse_without_fcntl() -> None:
    locks = Locks()
    with pytest.raises(BenchError, match="isn't supported on this platform"):
        locks.acquire(["port/swd4.0"], {})
    assert locks.held == []
    (locks.directory / "port").mkdir(parents=True)
    (locks.directory / "port" / "swd4.0.lock").write_text('{"pid": 1}')
    with pytest.raises(BenchError, match="isn't supported on this platform"):
        locks.holder_of("port/swd4.0")


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root opens any file")
def test_lock_file_of_another_account() -> None:
    locks = Locks()
    path = locks.directory / "port" / "swd4.0.lock"
    path.parent.mkdir(parents=True)
    path.touch()
    path.chmod(0o444)  # what another account's lock file is to this user
    with pytest.raises(BenchError, match="shared between accounts isn't supported") as e:
        locks.acquire(["port/swd4.0"], {})
    assert str(path) in str(e.value)
    assert locks.held == []
