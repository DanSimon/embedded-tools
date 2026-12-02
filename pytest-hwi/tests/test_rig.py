"""Tests for `Rig` and `rig_fixture`: validation and the per-test rig lifecycle."""

from __future__ import annotations

from typing import Any

import pytest

from pytest_hwi import Rig, rig_fixture

from .conftest import Bench


class Dummy(Rig[None]):
    def detect(self) -> bool:
        return True

    def open(self) -> None:
        return None


@pytest.mark.parametrize("name", ["none", "?", "has space", "", "a/b", ".hidden", ".."])
def test_invalid_names(name: str) -> None:
    with pytest.raises(ValueError):
        Dummy(name)


def test_valid_name() -> None:
    assert Dummy("nrf52833_dk-1.0+x").name == "nrf52833_dk-1.0+x"


def test_rig_fixture_arguments() -> None:
    with pytest.raises(TypeError):
        rig_fixture()
    bad: Any = "nrf52833"
    with pytest.raises(TypeError):
        rig_fixture(bad)
    with pytest.raises(ValueError):
        rig_fixture(Dummy("a"), Dummy("a"))


def test_two_rigs_with_one_name_are_an_error(bench: Bench) -> None:
    """A second rig with a name already registered, from another conftest, stops the run instead of being dropped."""
    bench.conftest("a = FileRig('board')\nboard = rig_fixture(a)\n")
    bench.conftest("other = rig_fixture(FileRig('board'))\n", subdir="sub")
    bench.pytester.makepyfile(**{"sub/test_x": "def test_x(other):\n    pass\n"})
    result = bench.pytester.runpytest()
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*two rigs are called board: <FileRig board> and <FileRig board>*"])


def test_one_rig_in_two_fixtures(bench: Bench) -> None:
    bench.conftest("a = FileRig('a')\nboard = rig_fixture(a)\nsame = rig_fixture(a)\n")
    bench.pytester.makepyfile("def test_x(board):\n    pass\n\ndef test_y(same):\n    pass\n")
    bench.connect("a")
    bench.pytester.runpytest().assert_outcomes(passed=2)


def test_connected_rig(bench: Bench) -> None:
    bench.conftest("a = FileRig('a')\nboard = rig_fixture(a)\n")
    bench.pytester.makepyfile("def test_x(board):\n    assert board == 'value-a'\n")
    bench.connect("a")
    bench.pytester.runpytest().assert_outcomes(passed=1)
    assert bench.events() == ["detect a", "open a", "close value-a"]


def test_setup_then_settle(bench: Bench) -> None:
    bench.conftest("a = FileRig('a', settle_s=5, connects_on_setup=True, setup_delay=0.2)\nboard = rig_fixture(a)\n")
    bench.pytester.makepyfile("def test_x(board):\n    pass\n")
    bench.pytester.runpytest().assert_outcomes(passed=1)
    events = bench.events()
    assert events[:3] == ["detect a", "setup a", "detect a"]
    assert events[-2:] == ["open a", "close value-a"]
    assert events.count("detect a") > 2  # polled while settling


def test_missing_rig_errors_and_times_out_once(bench: Bench) -> None:
    bench.conftest("a = FileRig('a', settle_s=0.3)\nboard = rig_fixture(a)\n")
    bench.pytester.makepyfile("def test_x(board):\n    pass\n\ndef test_y(board):\n    pass\n")
    result = bench.pytester.runpytest()
    result.assert_outcomes(errors=2)
    result.stdout.fnmatch_lines(["*RigNotDetected: rig a not detected after setup and 0.3s settle time*"])
    result.stdout.fnmatch_lines(["*rig a not detected; it already timed out earlier in this session*"])
    assert bench.events().count("setup a") == 1
    assert "open a" not in bench.events()


def test_raising_detect(bench: Bench) -> None:
    bench.conftest("a = FileRig('a', settle_s=0.1, detect_raises=True)\nboard = rig_fixture(a)\n")
    bench.pytester.makepyfile("def test_x(board):\n    pass\n")
    result = bench.pytester.runpytest()
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*rig a not detected (OSError: probe gone)*"])


def test_close_after_failure(bench: Bench) -> None:
    bench.conftest("a = FileRig('a')\nboard = rig_fixture(a)\n")
    bench.pytester.makepyfile("def test_x(board):\n    assert False\n")
    bench.connect("a")
    bench.pytester.runpytest().assert_outcomes(failed=1)
    assert bench.events()[-1] == "close value-a"


def test_parametrized_rig_fixture(bench: Bench) -> None:
    bench.conftest("board = rig_fixture(FileRig('a'), FileRig('b'))\n")
    bench.pytester.makepyfile(
        """
        import pytest

        @pytest.mark.parametrize("n", [1, 2])
        def test_x(board, n):
            assert board.startswith("value-")
        """
    )
    bench.connect("a", "b")
    result = bench.pytester.runpytest("-v", "--hwi-keep-order")
    result.assert_outcomes(passed=4)
    result.stdout.fnmatch_lines(["*test_x?a-1?*", "*test_x?a-2?*", "*test_x?b-1?*", "*test_x?b-2?*"])


def test_indirect_parametrization_by_name(bench: Bench) -> None:
    bench.conftest("board = rig_fixture(FileRig('a'), FileRig('b'))\n")
    bench.pytester.makepyfile(
        """
        import pytest

        @pytest.mark.parametrize("board", ["b"], indirect=True)
        def test_x(board):
            assert board == "value-b"
        """
    )
    bench.connect("b")
    bench.pytester.runpytest().assert_outcomes(passed=1)


def test_getfixturevalue_rig_is_not_locked(bench: Bench) -> None:
    bench.conftest("a = FileRig('a')\nboard = rig_fixture(a)\n")
    bench.pytester.makepyfile("def test_x(request):\n    request.getfixturevalue('board')\n")
    bench.connect("a")
    result = bench.pytester.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*rig a isn't locked by this session*"])


def test_rig_through_another_fixture(bench: Bench) -> None:
    bench.conftest(
        """
        a = FileRig('a')
        board = rig_fixture(a)

        import pytest

        @pytest.fixture
        def flashed(board):
            return board + "-flashed"
        """
    )
    bench.pytester.makepyfile("def test_x(flashed):\n    assert flashed == 'value-a-flashed'\n")
    bench.connect("a")
    bench.pytester.runpytest().assert_outcomes(passed=1)
