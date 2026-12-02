"""Tests for platform support: without `fcntl` (as on Windows) pytest still runs, with pytest-hwi's plugin off and a
single warning saying so, and the `hwi` command refuses with a clear message."""

from __future__ import annotations

import sys

import pytest

from pytest_hwi.cli import main

#: Runs pytest with `fcntl` unimportable, as on Windows, then says whether the real plugin was imported.
WITHOUT_FCNTL = """
import sys
sys.modules["fcntl"] = None
import pytest
code = pytest.main(sys.argv[1:])
print("plugin imported:", "pytest_hwi.plugin" in sys.modules)
sys.exit(code)
"""


def run_without_fcntl(pytester: pytest.Pytester, *args: str) -> pytest.RunResult:
    """Run pytest in a fresh interpreter that can't import `fcntl`."""
    return pytester.run(sys.executable, "-c", WITHOUT_FCNTL, "-p", "no:cacheprovider", *args)


def test_pytest_runs_without_fcntl(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_unit="def test_unit():\n    pass\n")
    result = run_without_fcntl(pytester, "-rw")
    assert result.ret == 0
    result.assert_outcomes(passed=1, warnings=1)
    out = result.stdout.str()
    assert out.count("HwiDisabledWarning:") == 1
    result.stdout.fnmatch_lines(
        [
            f"*HwiDisabledWarning: pytest-hwi isn't supported on this platform ({sys.platform}): it needs POSIX file "
            "locks (Linux or macOS), so its plugin is disabled"
        ]
    )
    result.stdout.fnmatch_lines(["plugin imported: False"])


def test_pytest_runs_without_fcntl_when_warnings_are_errors(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_unit="def test_unit():\n    pass\n")
    pytester.makeini("[pytest]\nfilterwarnings = error\n")
    result = run_without_fcntl(pytester)
    assert result.ret == 0
    result.assert_outcomes(passed=1)
    assert "INTERNALERROR" not in result.stdout.str() + result.stderr.str()
    result.stdout.fnmatch_lines(["HwiDisabledWarning: pytest-hwi isn't supported on this platform*plugin is disabled"])


def test_plugin_registers_nothing_without_fcntl(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_unit="def test_unit():\n    pass\n")
    result = run_without_fcntl(pytester, "--hwi-rigs", "board")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "unrecognized arguments: --hwi-rigs" in result.stderr.str()


def test_plugin_loads_where_supported(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_unit="def test_unit():\n    pass\n")
    pytester.makeconftest(
        "from pytest_hwi import Rig, rig_fixture\n"
        "class Board(Rig[None]):\n"
        "    def detect(self):\n"
        "        return True\n"
        "    def open(self):\n"
        "        return None\n"
        "board = rig_fixture(Board('board'))\n"
    )
    result = pytester.runpytest_subprocess("--hwi-rigs", "board")
    assert result.ret == 0
    result.assert_outcomes(passed=1)
    assert "HwiDisabledWarning" not in result.stdout.str()


def test_hwi_refuses_without_fcntl(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setitem(sys.modules, "fcntl", None)
    assert main(["publish"]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith(f"hwi isn't supported on this platform ({sys.platform})")
