"""Tests for `--hwi-check`: leasing, detecting and verifying the run's rigs without running a test, and its report."""

from __future__ import annotations

from pathlib import Path

import pytest

from probectl import Locks

from .conftest import Bench, git_commit_all, init_repo

HOLDER = {"pid": 4242, "host": "bench", "purpose": "pytest-hwi rigs b"}

#: Rigs `a` and `b` (a plain fixture each), `slow` (connects 0.2s after setup) and `bad` (fails `verify`).
RIGS = """
from probectl import Locks


class CheckedRig(FileRig):
    def verify(self):
        log("verify", self.name, *sorted({h.get("purpose", "") for _, h in Locks().status()}))
        if self.name == "bad":
            raise ValueError("not the board you're looking for")


a = rig_fixture(CheckedRig("a"))
b = rig_fixture(CheckedRig("b"))
slow = rig_fixture(CheckedRig("slow", settle_s=2.0, connects_on_setup=True, setup_delay=0.2))
bad = rig_fixture(CheckedRig("bad"))
"""

TESTS = """
def test_a(a):
    pass

def test_ab(a, b):
    pass

def test_slow(slow):
    pass

def test_bad(bad):
    pass

def test_plain():
    pass
"""


@pytest.fixture
def suite(bench: Bench) -> Bench:
    bench.conftest(RIGS)
    bench.pytester.makepyfile(TESTS)
    bench.connect("a", "b", "bad")
    return bench


def test_all_ready(suite: Bench) -> None:
    result = suite.pytester.runpytest("--hwi-check", "--hwi-rigs", "a,b,slow")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(
        [
            "pytest-hwi: checked the rigs this run uses (4 tests selected, 1 deselected):",
            "  a      ready",
            "  b      ready",
            "  slow   ready",
            "  bad    not selected: not in --hwi-rigs",
            "pytest-hwi: this wouldn't be a complete run, so it would record nothing:",
            "  - *",
            "pytest-hwi: all 3 rigs this run uses are ready",
        ]
    )
    assert result.parseoutcomes() == {"deselected": 1}
    events = suite.events()
    assert not [e for e in events if e.startswith(("open", "close"))]
    assert "setup slow" in events  # brought up after its settle time
    purpose = "pytest-hwi check, rigs a, b, slow"
    verifies = [e for e in events if e.startswith("verify")]
    assert verifies == [f"verify a {purpose}", f"verify b {purpose}", f"verify slow {purpose}"]
    assert Locks().status() == []


def test_not_ready_rigs_exit_1(suite: Bench) -> None:
    (suite.path / "b.present").unlink()
    result = suite.pytester.runpytest("--hwi-check")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(
        [
            "  a      ready",
            "  b      not detected after setup and 0.3s settle time; every rig is selected because *",
            "  bad    failed its check (ValueError: not the board you're looking for)",
            "  slow   ready",
            "pytest-hwi: 2 of 4 rigs this run uses aren't ready",
        ]
    )
    assert "setup b" in suite.events()


def test_detect_error_message(suite: Bench) -> None:
    suite.conftest(RIGS + "\nraising = rig_fixture(FileRig('raising', settle_s=0.1, detect_raises=True))\n")
    suite.pytester.makepyfile(test_raising="def test_r(raising):\n    pass\n")
    result = suite.pytester.runpytest("--hwi-check", "--hwi-rigs", "raising")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["  raising   not detected (OSError: probe gone) after setup and 0.1s settle time"])


#: Rigs whose `setup` or `verify` raises, fails or skips, and `works`, checked after them.
HOOK_RIGS = """
import pytest


class Raising(FileRig):
    def __init__(self, name, hook, raise_):
        super().__init__(name, settle_s=0.1)
        self.hook, self.raise_ = hook, raise_

    def setup(self):
        if self.hook == "setup":
            self.raise_()

    def verify(self):
        if self.hook == "verify":
            self.raise_()


def error():
    raise RuntimeError("relay stuck")


def fail():
    pytest.fail("said no")


def skip():
    pytest.skip("not today")


def exit_():
    pytest.exit("stop everything")


setup_error = rig_fixture(Raising("setup_error", "setup", error))
setup_fail = rig_fixture(Raising("setup_fail", "setup", fail))
setup_skip = rig_fixture(Raising("setup_skip", "setup", skip))
verify_fail = rig_fixture(Raising("verify_fail", "verify", fail))
verify_skip = rig_fixture(Raising("verify_skip", "verify", skip))
verify_exit = rig_fixture(Raising("verify_exit", "verify", exit_))
works = rig_fixture(FileRig("works"))
"""

HOOK_TESTS = """
def test_setup_error(setup_error): pass
def test_setup_fail(setup_fail): pass
def test_setup_skip(setup_skip): pass
def test_verify_fail(verify_fail): pass
def test_verify_skip(verify_skip): pass
def test_verify_exit(verify_exit): pass
def test_fine(works): pass
"""


def test_hook_errors_fails_and_skips(bench: Bench) -> None:
    bench.conftest(HOOK_RIGS)
    bench.pytester.makepyfile(HOOK_TESTS)
    bench.connect("verify_fail", "verify_skip", "works")
    rigs = "setup_error,setup_fail,setup_skip,verify_fail,verify_skip,works"
    result = bench.pytester.runpytest("--hwi-check", "--hwi-rigs", rigs)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(
        [
            "  setup_error   setup failed (RuntimeError: relay stuck)",
            "  setup_fail    setup failed (Failed: said no)",
            "  setup_skip    setup skipped the test (not today)",
            "  verify_fail   failed its check (Failed: said no)",
            "  verify_skip   its check skipped the test (not today)",
            "  works         ready",
            "pytest-hwi: 5 of 6 rigs this run uses aren't ready",
        ]
    )
    assert "INTERNALERROR" not in result.stdout.str()


def test_hook_exit_stops_the_check(bench: Bench) -> None:
    bench.conftest(HOOK_RIGS)
    bench.pytester.makepyfile(HOOK_TESTS)
    bench.connect("verify_exit", "works")
    result = bench.pytester.runpytest("--hwi-check", "--hwi-rigs", "verify_exit,works")
    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.fnmatch_lines(["*stop everything*"])
    assert "INTERNALERROR" not in result.stdout.str()
    assert Locks().status() == []


def test_busy_rig_is_reported_and_the_rest_checked(suite: Bench) -> None:
    with Locks() as other:
        other.acquire(["rig/b"], HOLDER)
        result = suite.pytester.runpytest("--hwi-check", "--hwi-rigs", "a,b", "--hwi-wait")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(
        [
            "  a      ready",
            "  b      busy: rig b held by pid 4242 on bench (pytest-hwi rigs b)",
            "pytest-hwi: 1 of 2 rigs this run uses aren't ready",
        ]
    )
    assert "verify a pytest-hwi check, rigs a pytest-hwi rigs b" in suite.events()
    assert {e.split()[1] for e in suite.events()} == {"a"}


def test_k_narrows_the_rigs_checked(suite: Bench) -> None:
    result = suite.pytester.runpytest("--hwi-check", "-k", "test_a and not ab")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(
        [
            "pytest-hwi: checked the rigs this run uses (1 test selected, 4 deselected):",
            "  a      ready",
            "  b      not checked: no selected test uses it",
            "pytest-hwi: the rig this run uses is ready",
        ]
    )
    assert {e.split()[1] for e in suite.events()} == {"a"}


def test_named_rig_not_on_this_machine(bench: Bench) -> None:
    bench.conftest(
        """
        class GoneRig(FileRig):
            def resources(self):
                return ["thing/gone"]

            def available(self):
                return False

        gone = rig_fixture(GoneRig("gone"))
        here = rig_fixture(FileRig("here"))
        """
    )
    bench.pytester.makepyfile("def test_gone(gone):\n    pass\n\ndef test_here(here):\n    pass\n")
    bench.connect("here")
    result = bench.pytester.runpytest("--hwi-check", "--hwi-rigs", "gone,here")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(
        ["  gone   unavailable: it isn't on this machine (see `--hwi-rigs '?'`)", "  here   ready"]
    )
    assert "detect gone" not in bench.events()

    result = bench.pytester.runpytest("--hwi-check")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(["  here   ready", "  gone   not selected: not on this machine"])


def test_complete_run_preview_and_no_result_file(suite: Bench, tmp_path: Path) -> None:
    out = tmp_path / "out"
    (suite.path / "pyproject.toml").write_text(
        f'[tool.pytest.ini_options]\nhwi_results = "{out}/r-{{commit}}.json"\nhwi_paths = ["."]\n'
    )
    init_repo(suite.path)
    git_commit_all(suite.path)
    result = suite.pytester.runpytest("--hwi-check", "--hwi-rigs", "a,b,slow,bad")
    result.stdout.fnmatch_lines(
        ["pytest-hwi: this would be a complete run, recording hwi, hwi/a, hwi/b, hwi/bad, hwi/slow"]
    )
    result.stdout.no_fnmatch_line("*no result written*")
    assert not out.exists()


def test_no_rig_used(suite: Bench) -> None:
    result = suite.pytester.runpytest("--hwi-check", "--hwi-rigs", "none")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(["pytest-hwi: the selected tests use no rig, so there was nothing to check"])
    assert suite.events() == []


def test_collection_error_stops_as_usual(suite: Bench) -> None:
    suite.pytester.makepyfile(test_broken="raise ImportError('nope')")
    result = suite.pytester.runpytest("--hwi-check")
    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.no_fnmatch_line("*checked the rigs*")
    assert suite.events() == []


def test_collect_only_and_listing_win(suite: Bench) -> None:
    result = suite.pytester.runpytest("--hwi-check", "--collect-only")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.no_fnmatch_line("*checked the rigs*")
    result = suite.pytester.runpytest("--hwi-check", "--hwi-rigs", "?")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(["Rigs this suite knows*"])
    assert suite.events() == []


def test_xdist_is_a_usage_error(suite: Bench) -> None:
    pytest.importorskip("xdist")
    result = suite.pytester.runpytest("--hwi-check", "-n", "2")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*--hwi-check can't run under pytest-xdist: run it without -n*"])


def test_rig_taken_between_lookup_and_lease(bench: Bench) -> None:
    """Another session takes a rig's resource after the busy lookup: nothing is checked, and the check fails."""
    bench.conftest(
        """
        from probectl import Locks

        other = Locks()

        class RacedRig(FileRig):
            calls = 0

            def resources(self):
                return ["thing/x"]

            def available(self):
                RacedRig.calls += 1
                if RacedRig.calls == 2:  # the lease's own look, after the busy lookup
                    other.acquire(["thing/x"], {"pid": 4242, "host": "bench"})
                return True

        raced = rig_fixture(RacedRig("raced"))
        here = rig_fixture(FileRig("here"))
        """
    )
    bench.pytester.makepyfile("def test_raced(raced):\n    pass\n\ndef test_here(here):\n    pass\n")
    bench.connect("raced", "here")
    result = bench.pytester.runpytest("--hwi-check", "--hwi-rigs", "raced,here")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(
        [
            "  here    not checked",
            "  raced   not checked",
            "pytest-hwi: couldn't lease the rigs, so none was checked: thing x is in use by pid 4242 on bench*",
            "pytest-hwi: 2 of 2 rigs this run uses aren't ready",
        ]
    )
    assert bench.events() == []
    assert [name for name, _ in Locks().status()] == ["thing/x"]  # only the other session's
