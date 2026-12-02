"""Tests for `--hwi-wait` under default selection: rigs that can't tell whether they're here are brought up once
leased, and the ones that aren't detected are deselected and their locks released."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from probectl import Locks

from .conftest import Bench, git_commit_all, init_repo

#: Rigs `a` and `b` can't tell (`available()` is None) and share the lock `bench/shared`; `b` also uses
#: `bench/only-b`. `sure` says it's here.
RIGS = """
class Shared(FileRig):
    def resources(self):
        return ["bench/shared", "bench/only-b"] if self.name == "b" else ["bench/shared"]


class Sure(FileRig):
    def available(self):
        return True


class BadSetup(FileRig):
    def setup(self):
        log("setup", self.name)
        raise RuntimeError("relay stuck")


a = rig_fixture(Shared("a"))
b = rig_fixture(Shared("b"))
sure = rig_fixture(Sure("sure"))
bad = rig_fixture(BadSetup("bad"))
"""

#: `test_a` checks which locks the session holds while it runs.
TESTS = """
import pytest
from probectl import Busy, Locks


def free(name):
    locks = Locks()
    try:
        locks.acquire([name], {})
    except Busy:
        return False
    locks.release()
    return True


def test_a(a):
    assert {n: free(n) for n in ("rig/a", "bench/shared", "rig/b", "bench/only-b")} == {
        "rig/a": False, "bench/shared": False, "rig/b": True, "bench/only-b": True,
    }


def test_b(b):
    pass


def test_plain():
    pass
"""

HOLDER = {"pid": 4242, "host": "bench", "purpose": "someone else"}
DROPPED_B = "pytest-hwi: not detected once leased, so deselected: b (after setup and 0.3s settle time)"


@pytest.fixture
def out(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Where the suite's result file goes."""
    return tmp_path_factory.mktemp("out")


@pytest.fixture
def suite(bench: Bench, out: Path) -> Bench:
    """A committed repo with `a` and `sure` connected and `b` not, recording results in `out`."""
    init_repo(bench.path)
    (bench.path / "pyproject.toml").write_text(
        f'[tool.pytest.ini_options]\nhwi_paths = ["."]\nhwi_results = "{out}/r.json"\n'
    )
    bench.conftest(RIGS)
    (bench.path / "test_hw.py").write_text(TESTS)
    bench.connect("a", "sure")
    git_commit_all(bench.path)
    return bench


def deselect(*args: str) -> list[str]:
    return [arg for name in args for arg in ("--deselect", f"test_hw.py::{name}")]


def result_file(out: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((out / "r.json").read_text())
    return data


def write_tests(bench: Bench, extra: str) -> None:
    (bench.path / "test_hw.py").write_text(TESTS + extra)
    git_commit_all(bench.path)


def test_absent_rig_is_deselected_and_its_locks_released(suite: Bench, out: Path) -> None:
    result = suite.pytester.runpytest("--hwi-wait")
    result.assert_outcomes(passed=2, deselected=1)
    result.stdout.fnmatch_lines([DROPPED_B])
    assert "setup b" in suite.events()
    doc = result_file(out)
    assert doc["selected_rigs"] == ["a", "bad", "sure"]
    assert list(doc["rigs"]) == ["a"]
    result.stdout.fnmatch_lines(["pytest-hwi: recorded * (hwi passed, hwi/a passed) in *"])
    assert Locks().status() == []


def test_waits_for_shared_hardware_then_drops_the_absent_rig(suite: Bench) -> None:
    other = Locks()
    other.acquire(["bench/shared"], HOLDER)
    threading.Timer(0.5, other.release).start()
    result = suite.pytester.runpytest("--hwi-wait")
    result.assert_outcomes(passed=2, deselected=1)
    result.stdout.fnmatch_lines(["*waiting for bench shared, in use by pid 4242*", DROPPED_B])


def test_without_wait_the_absent_rig_errors(suite: Bench) -> None:
    result = suite.pytester.runpytest()
    result.assert_outcomes(passed=1, failed=1, errors=1)  # test_a sees rig/b held too
    assert "not detected once leased" not in result.stdout.str()


def test_named_absent_rig_still_errors(suite: Bench) -> None:
    result = suite.pytester.runpytest("--hwi-wait", "--hwi-rigs", "a,b", *deselect("test_a"))
    result.assert_outcomes(passed=1, errors=1, deselected=1)
    assert "not detected once leased" not in result.stdout.str()


def test_a_test_needing_the_absent_rig_blocks_recording_the_other(suite: Bench, out: Path) -> None:
    write_tests(suite, "\n\ndef test_ab(a, b):\n    pass\n")
    result = suite.pytester.runpytest("--hwi-wait")
    result.assert_outcomes(passed=2, deselected=2)
    result.stdout.fnmatch_lines([DROPPED_B, "pytest-hwi: hwi/a not recorded: tests using a need rigs not selected"])
    assert result_file(out)["rigs"] == {}


def test_rig_that_says_it_is_here_is_not_dropped(suite: Bench) -> None:
    (suite.path / "sure.present").unlink()
    write_tests(suite, "\n\ndef test_with_sure(sure):\n    pass\n")
    result = suite.pytester.runpytest("--hwi-wait", *deselect("test_b"))
    result.assert_outcomes(passed=2, errors=1, deselected=1)
    result.stdout.fnmatch_lines(["*rig sure not detected after setup*"])


def test_setup_raising_deselects(suite: Bench) -> None:
    write_tests(suite, "\n\ndef test_with_bad(bad):\n    pass\n")
    result = suite.pytester.runpytest("--hwi-wait", *deselect("test_b"))
    result.assert_outcomes(passed=2, deselected=2)
    result.stdout.fnmatch_lines(
        ["pytest-hwi: not detected once leased, so deselected: bad (setup failed (RuntimeError: relay stuck))"]
    )
    assert suite.events().count("setup bad") == 1


def test_check_reports_the_absent_rig_as_not_selected(suite: Bench) -> None:
    result = suite.pytester.runpytest("--hwi-check", "--hwi-wait")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(
        [
            "pytest-hwi: checked the rigs this run uses (2 tests selected, 1 deselected):",
            "  a      ready",
            "  b      not selected: not detected once leased (after setup and 0.3s settle time)",
            "  bad    not checked: no selected test uses it",
            "  sure   not checked: no selected test uses it",
            "pytest-hwi: this would be a complete run, recording hwi, hwi/a",
            "pytest-hwi: the rig this run uses is ready",
        ]
    )
    result = suite.pytester.runpytest("--hwi-check")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["  b      not detected after setup*"])


def test_listing_says_selected_if_detected(suite: Bench) -> None:
    result = suite.pytester.runpytest("--hwi-rigs", "?", "--hwi-wait")
    result.stdout.fnmatch_lines(
        ["  a       1 test   selected if detected", "*", "*", "*", "*", "*", "  sure   0 tests   selected"]
    )
    result = suite.pytester.runpytest("--hwi-rigs", "?")
    result.stdout.fnmatch_lines(["  a       1 test   selected"])
    result = suite.pytester.runpytest("--hwi-rigs", "a,?", "--hwi-wait")
    result.stdout.fnmatch_lines(["  a       1 test   selected"])


def test_parallel_run_drops_the_absent_rig(suite: Bench, out: Path) -> None:
    pytest.importorskip("xdist")
    result = suite.pytester.runpytest("-n", "2", "--hwi-wait")
    result.assert_outcomes(passed=2, deselected=1)
    result.stdout.fnmatch_lines([DROPPED_B, "pytest-hwi: 1 partition, so rig tests run one at a time"])
    assert list(result_file(out)["rigs"]) == ["a"]
