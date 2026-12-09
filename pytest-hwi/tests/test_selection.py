"""Tests for rig selection: `--hwi-rigs`, `HWI_RIGS`, and which tests a rig set selects."""

from __future__ import annotations

import pytest

from pytest_hwi.collection import parse_rig_selection

from .conftest import Bench

TESTS = """
def test_plain():
    pass

def test_board(board):
    pass

def test_probe(probe):
    pass

def test_both(board, probe):
    pass
"""


@pytest.fixture
def suite(bench: Bench) -> Bench:
    bench.conftest(
        "a = FileRig('a')\n"
        "a.description = 'board a on probe port 1'\n"
        "board = rig_fixture(a, FileRig('b'))\n"
        "probe = rig_fixture(FileRig('p'))\n"
    )
    bench.pytester.makepyfile(TESTS)
    bench.connect("a", "b", "p")
    return bench


def passed(result: pytest.HookRecorder) -> list[str]:
    reports = result.getreports("pytest_runtest_logreport")
    return sorted(r.nodeid.split("::")[-1] for r in reports if r.when == "call" and r.passed)


def test_subset_selection(suite: Bench) -> None:
    result = suite.pytester.inline_run("--hwi-rigs", "a,p")
    assert passed(result) == ["test_board[a]", "test_both[a]", "test_plain", "test_probe"]


def test_per_parameter(suite: Bench) -> None:
    result = suite.pytester.runpytest("--hwi-rigs", "b")
    result.assert_outcomes(passed=2, deselected=4)


def test_none_selects_only_rigless_tests(suite: Bench) -> None:
    result = suite.pytester.runpytest("--hwi-rigs", "none")
    result.assert_outcomes(passed=1, deselected=5)
    assert suite.events() == []


def test_default_is_every_rig(suite: Bench) -> None:
    suite.pytester.runpytest().assert_outcomes(passed=6)


def test_env_and_cli(suite: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HWI_RIGS", "p, other_projects_rig")
    suite.pytester.runpytest().assert_outcomes(passed=2, deselected=4)
    suite.pytester.runpytest("--hwi-rigs", "a").assert_outcomes(passed=2, deselected=4)


def test_unknown_cli_rig(suite: Bench) -> None:
    result = suite.pytester.runpytest("--hwi-rigs", "a,zz")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*unknown rig zz. Rigs this suite knows: a, b, p*"])


def test_list_rigs(suite: Bench) -> None:
    result = suite.pytester.runpytest("--hwi-rigs", "?")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(
        [
            "Rigs this suite knows (neither --hwi-rigs nor HWI_RIGS is set: every rig this machine has is selected):",
            "",
            "  a   board a on probe port 1   2 tests   selected",
            "      can't tell from here: --hwi-check runs its detect",
            "  b                             2 tests   selected",
            "*",
            "  p                             3 tests   selected",
            "*",
            "",
            "  1 test needs no rig.",
            "  This wouldn't be a complete run, so it would record nothing:",
            "    - the run's paths (.) aren't exactly hwi_paths (hwtests)",
            "    - not in a git repository with a commit",
        ]
    )
    assert "ERROR" not in result.stdout.str() + result.stderr.str()
    assert "pytest-hwi:" not in result.stdout.str()
    assert "passed" not in result.stdout.str()
    assert suite.events() == []


def test_list_rigs_under_xdist(suite: Bench) -> None:
    """Under -n, the controller collects and lists, takes no lease, and no worker runs a test."""
    result = suite.pytester.runpytest("--hwi-rigs", "?", "-n", "2")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(
        [
            "Rigs this suite knows (neither --hwi-rigs nor HWI_RIGS is set: every rig this machine has is selected):",
            "",
            "  a   board a on probe port 1   2 tests   selected",
            "*",
            "  1 test needs no rig.",
            "*no tests ran*",
        ]
    )
    assert "passed" not in result.stdout.str()
    assert suite.events() == []


def test_list_rigs_previews_the_selection(suite: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    result = suite.pytester.runpytest("--hwi-rigs", "a, ?")
    result.stdout.fnmatch_lines(
        [
            "Rigs this suite knows (--hwi-rigs selects a):",
            "  a   * selected",
            "  b   * not in --hwi-rigs",
            "  p   * not in --hwi-rigs",
        ]
    )
    result = suite.pytester.runpytest("--hwi-rigs", "none,?")
    result.stdout.fnmatch_lines(["Rigs this suite knows (--hwi-rigs selects no rig):", "  a   * not in --hwi-rigs"])
    monkeypatch.setenv("HWI_RIGS", "p,other")
    result = suite.pytester.runpytest("--hwi-rigs", "?")
    result.stdout.fnmatch_lines(
        ["Rigs this suite knows (HWI_RIGS selects p):", "  a   * not in HWI_RIGS", "  p   * selected"]
    )
    # The names besides `?` are strict, as in a run.
    result = suite.pytester.runpytest("--hwi-rigs", "zz,?")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*unknown rig zz*"])


def test_list_rigs_counts_follow_k_and_v_lists_tests(suite: Bench) -> None:
    result = suite.pytester.runpytest("--hwi-rigs", "?", "-k", "both", "-v")
    result.stdout.fnmatch_lines(
        [
            "  a   * 1 test   selected",
            "*",
            "        test_list_rigs_counts_follow_k_and_v_lists_tests.py::test_both[[]a]",
            "  b   * 1 test   selected",
            "*",
            "*::test_both[[]b]",
            "  p   *2 tests   selected",
            "*",
            "*::test_both[[]a]",
            "*::test_both[[]b]",
        ]
    )
    assert "need no rig" not in result.stdout.str()
    result.stdout.fnmatch_lines(["    - 4 test(s) deselected by -k, -m, --deselect or similar"])


def test_list_rigs_shows_rig_lock_holder(suite: Bench) -> None:
    from probectl import Locks

    with Locks() as other:
        other.acquire(["rig/p"], {"pid": 4242, "repo": "/src/acme", "purpose": "pytest-hwi rigs p"})
        result = suite.pytester.runpytest("--hwi-rigs", "?")
        assert Locks().status() == [("rig/p", other.holder_of("rig/p"))]
    result.stdout.fnmatch_lines(["  p   *", "*", "      rig lock held by pid 4242 (acme, pytest-hwi rigs p)"])


def test_list_rigs_touches_no_rig(bench: Bench) -> None:
    bench.conftest("board = rig_fixture(FileRig('a', detect_raises=True))\n")
    bench.pytester.makepyfile("def test_board(board):\n    pass\n")
    result = bench.pytester.runpytest("--hwi-rigs", "?")
    assert result.ret == pytest.ExitCode.OK
    assert bench.events() == []


def test_list_rigs_unavailable_rig(bench: Bench) -> None:
    bench.conftest(
        "class Gone(FileRig):\n"
        "    def available(self):\n"
        "        return False\n"
        "gone = rig_fixture(Gone('gone'))\n"
        "here = rig_fixture(FileRig('here'))\n"
    )
    bench.pytester.makepyfile("def test_gone(gone):\n    pass\n\ndef test_here(here):\n    pass\n")
    result = bench.pytester.runpytest("--hwi-rigs", "?")
    result.stdout.fnmatch_lines(["  gone   1 test   not on this machine", "         not on this machine"])
    result = bench.pytester.runpytest("--hwi-rigs", "gone,?")
    result.stdout.fnmatch_lines(["  gone   1 test   selected, but not on this machine"])


def test_list_rigs_none(bench: Bench) -> None:
    bench.pytester.makepyfile("def test_x():\n    pass\n")
    result = bench.pytester.runpytest("--hwi-rigs", "?")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(["This suite defines no rigs.", "", "  1 test needs no rig."])


def test_list_rigs_collection_error(suite: Bench) -> None:
    suite.pytester.makepyfile(test_broken="import nonexistent_module\n")
    result = suite.pytester.runpytest("--hwi-rigs", "?")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(
        [
            "Rigs this suite knows*",
            "    - 1 collection error(s)",
            "*may be missing rigs*",
            "*ModuleNotFoundError*nonexistent_module*",
        ]
    )


def test_question_mark_in_env_is_ignored(suite: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HWI_RIGS", "p,?")
    suite.pytester.runpytest().assert_outcomes(passed=2, deselected=4)


def test_missing_rig_hint_on_default_selection(suite: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    (suite.path / "p.present").unlink()
    hint = "*every rig is selected because neither --hwi-rigs nor HWI_RIGS is set*"
    result = suite.pytester.runpytest("-k", "test_probe")
    result.assert_outcomes(errors=1, deselected=5)
    result.stdout.fnmatch_lines(["*rig p not detected after setup*" + hint[1:]])
    result = suite.pytester.runpytest("-k", "test_probe", "--hwi-rigs", "p")
    result.assert_outcomes(errors=1, deselected=5)
    assert "every rig is selected" not in result.stdout.str()
    monkeypatch.setenv("HWI_RIGS", "p")
    result = suite.pytester.runpytest("-k", "test_probe")
    result.assert_outcomes(errors=1, deselected=5)
    assert "every rig is selected" not in result.stdout.str()


def test_parse_rig_selection() -> None:
    known = {"a", "b"}
    assert parse_rig_selection(None, None, known) == (known, True)
    assert parse_rig_selection(None, "  ", known) == (known, True)
    assert parse_rig_selection("none", "a", known) == (frozenset(), False)
    assert parse_rig_selection("", None, known) == (frozenset(), False)
    assert parse_rig_selection(None, "b,c", known) == ({"b"}, False)
    assert parse_rig_selection(None, "b,?", known) == ({"b"}, False)
    with pytest.raises(pytest.UsageError, match="defines no rigs"):
        parse_rig_selection("a", None, set())


def test_unit_tests_unaffected(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HWI_RIGS", "a")
    bench.pytester.makepyfile("def test_x():\n    pass\n")
    bench.pytester.runpytest().assert_outcomes(passed=1)
