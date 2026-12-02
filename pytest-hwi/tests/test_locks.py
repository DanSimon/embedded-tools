"""Tests for rig locks (probectl `rig/<name>` locks): across sessions, with `--hwi-wait`, and when the holder dies."""

from __future__ import annotations

import os
import subprocess
import sys
import threading

import pytest

from probectl import Locks

from .conftest import Bench

HOLDER = {"pid": 4242, "host": "bench", "repo": "/src/other", "worktree": "/src/other", "started": "then"}


@pytest.fixture
def suite(bench: Bench) -> Bench:
    bench.conftest("board = rig_fixture(FileRig('a'))\n")
    bench.pytester.makepyfile("def test_x(board):\n    pass\n\ndef test_plain():\n    pass\n")
    bench.connect("a")
    return bench


def test_busy_rig_stops_the_run(suite: Bench) -> None:
    other = Locks()
    other.acquire(["rig/a"], HOLDER)
    try:
        result = suite.pytester.runpytest()
    finally:
        other.release()
    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.fnmatch_lines(["*rig a is in use by pid 4242 on bench, repo /src/other*--hwi-wait*"])
    assert suite.events() == []


def test_wait_for_busy_rig(suite: Bench) -> None:
    other = Locks()
    other.acquire(["rig/a"], HOLDER)
    threading.Timer(0.5, other.release).start()
    result = suite.pytester.runpytest("--hwi-wait")
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(["*waiting for rig a, in use by pid 4242*"])


def test_collect_only_and_rigless_runs_take_no_locks(suite: Bench) -> None:
    other = Locks()
    other.acquire(["rig/a"], HOLDER)
    try:
        assert suite.pytester.runpytest("--collect-only").ret == pytest.ExitCode.OK
        suite.pytester.runpytest("--hwi-rigs", "none").assert_outcomes(passed=1, deselected=1)
    finally:
        other.release()


def test_lock_held_during_run_and_released_after(suite: Bench) -> None:
    suite.pytester.makepyfile(
        test_check="""
        import pytest
        from probectl import Busy, Locks

        def test_held(board):
            with pytest.raises(Busy):
                Locks().acquire(["rig/a"], {})
        """
    )
    suite.pytester.runpytest().assert_outcomes(passed=3)
    after = Locks()
    after.acquire(["rig/a"], HOLDER)
    after.release()


def test_dead_holder(suite: Bench) -> None:
    code = "import sys, time; from probectl import Locks; locks = Locks(); locks.acquire(['rig/a'], {'pid': 1}); print('ok', flush=True); time.sleep(60)"
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=os.environ.copy())
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "ok"
        assert suite.pytester.runpytest().ret == pytest.ExitCode.INTERRUPTED
    finally:
        proc.kill()
        proc.wait()
    suite.pytester.runpytest().assert_outcomes(passed=2)
