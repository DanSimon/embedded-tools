"""Tests for progress output: `step`, step records in the captured log, the `-v` step lines and the live line."""

from __future__ import annotations

import fcntl
import os
import pty
import re
import struct
import subprocess
import sys
import termios
import time
import types

import pytest

from pytest_hwi import progress, step

from .conftest import Bench

#: A test that names two steps, one as a context manager, and passes.
STEPS_TEST = """
from pytest_hwi import step

def test_x(board):
    step("flash blinky.elf")
    with step("wait for 3 blinks"):
        pass
"""

#: A rig that's brought up by `setup`, so its set-up step is named.
SLOW_RIG = "a = FileRig('a', settle_s=5, connects_on_setup=True, setup_delay=0.1)\nboard = rig_fixture(a)\n"

#: The live line as drawn: clear to the end of the line, the status, and the cursor moved back over it.
DRAW = re.compile(rb"\x1b\[K \xe2\x96\xb8 [^\x1b]*\x1b\[\d+D")


def section(lines: list[str], title: str) -> list[str]:
    """Return the lines of the first report section called `title`, up to the next section or summary."""
    i = next(i for i, line in enumerate(lines) if re.fullmatch(rf"-+ {title} -+", line))
    j = next(
        j for j in range(i + 1, len(lines)) if re.match(r"[-=_]{3,} ", lines[j]) or lines[j].startswith("pytest-hwi:")
    )
    return lines[i + 1 : j]


def records(lines: list[str]) -> list[tuple[str, str]]:
    """Return each captured log line's location (without the line number) and message."""
    found = []
    for line in lines:
        _, where, message = line.split(None, 2)
        found.append((where.rsplit(":", 1)[0], message))
    return found


def test_steps_are_in_the_captured_log(bench: Bench) -> None:
    """A failing test's captured log lists its steps and pytest-hwi's logged phases, in order, at the caller's
    location, without the live-only `bring up` and `run`."""
    bench.conftest(SLOW_RIG)
    bench.pytester.makepyfile(
        test_x="""
        from pytest_hwi import step

        def test_x(board):
            step("flash blinky.elf")
            with step("wait for 3 blinks"):
                pass
            assert False
        """
    )
    result = bench.pytester.runpytest()
    result.assert_outcomes(failed=1)
    lines = result.stdout.lines
    assert records(section(lines, "Captured log setup")) == [
        ("pytest_hwi.steps:rig.py", "set up a, waiting up to 5s for it"),
        ("pytest_hwi.steps:rig.py", "open a"),
    ]
    assert records(section(lines, "Captured log call")) == [
        ("pytest_hwi.steps:test_x.py", "flash blinky.elf"),
        ("pytest_hwi.steps:test_x.py", "wait for 3 blinks"),
    ]
    assert records(section(lines, "Captured log teardown")) == [("pytest_hwi.steps:rig.py", "close a")]


def test_verify_is_a_step_when_the_rig_has_one(bench: Bench) -> None:
    """A rig's first use logs its verify step if it defines `verify`, and only then."""
    bench.conftest(
        "class Checked(FileRig):\n    def verify(self):\n        pass\n\n"
        "a = Checked('a')\nboard = rig_fixture(a)\nb = FileRig('b')\nother = rig_fixture(b)\n"
    )
    bench.connect("a", "b")
    bench.pytester.makepyfile(test_x="def test_x(board, other):\n    assert False\n")
    result = bench.pytester.runpytest()
    setup = records(section(result.stdout.lines, "Captured log setup"))
    assert [message for _, message in setup] == ["verify a", "open a", "open b"]


def test_a_level_the_user_set_is_kept(bench: Bench) -> None:
    """A level set on the steps logger before pytest-hwi configures wins over the INFO it would set."""
    bench.conftest(SLOW_RIG + "import logging\nlogging.getLogger('pytest_hwi.steps').setLevel(logging.WARNING)\n")
    bench.pytester.makepyfile(test_x="from pytest_hwi import step\n\ndef test_x(board):\n    step('hi')\n    1/0\n")
    result = bench.pytester.runpytest()
    result.assert_outcomes(failed=1)
    assert "Captured log" not in result.stdout.str()


def test_step_context_manager_restores_the_previous_step() -> None:
    """A step used as a context manager ends with its block and brings back the step before it; a plain step
    replaces the current one."""
    step("outer")
    assert progress._current == "outer"
    with step("inner"):
        assert progress._current == "inner"
        step("replaced")
        assert progress._current == "replaced"
    assert progress._current == "outer"


def test_a_step_ending_after_its_phase_restores_nothing() -> None:
    """A context-manager step that ends after a phase reset leaves the new phase's step alone."""
    with step("old"):
        progress._reset("new phase")
    assert progress._current == "new phase"


VERBOSE_LINES = [
    "test_x.py::test_x ",
    "    set up a, waiting up to 5s for it",
    "    flash blinky.elf",
    "    wait for 3 blinks",
]


@pytest.mark.parametrize("args", [(), ("-s",), ("--capture=sys",)], ids=["fd", "no-capture", "sys"])
def test_verbose_prints_steps_between_id_and_outcome(bench: Bench, args: tuple[str, ...]) -> None:
    """With `-v`, the steps that say something print under the test's id, which pytest writes again before the
    outcome, with no blank line."""
    bench.conftest(SLOW_RIG)
    bench.pytester.makepyfile(test_x=STEPS_TEST)
    result = bench.pytester.runpytest_subprocess("-v", *args)
    result.assert_outcomes(passed=1)
    lines = result.stdout.lines
    i = lines.index(VERBOSE_LINES[0])
    assert [line.rstrip() for line in lines[i : i + 4]] == [line.rstrip() for line in VERBOSE_LINES]
    assert re.fullmatch(r"test_x\.py::test_x PASSED( +\[100%\])?", lines[i + 4])


def test_test_output_after_a_step_line_is_spaced(bench: Bench) -> None:
    """Without capture, what the test prints after a step line is separated from it, as pytest separates it from
    the test's id."""
    bench.conftest(SLOW_RIG)
    bench.pytester.makepyfile(
        test_x="from pytest_hwi import step\n\ndef test_x(board):\n    step('s')\n    print('out')\n"
    )
    result = bench.pytester.runpytest_subprocess("-v", "-s")
    result.assert_outcomes(passed=1)
    assert "    s out" in result.stdout.lines


def test_verbose_steps_in_process(bench: Bench) -> None:
    """In-process runs, whose output stream has no descriptor, print the steps through pytest's reporter."""
    bench.conftest(SLOW_RIG)
    bench.pytester.makepyfile(test_x=STEPS_TEST)
    result = bench.pytester.runpytest("-v")
    lines = result.stdout.lines
    i = lines.index(VERBOSE_LINES[0])
    assert [line.rstrip() for line in lines[i : i + 4]] == [line.rstrip() for line in VERBOSE_LINES]
    assert lines[i + 4].startswith("test_x.py::test_x PASSED")


@pytest.mark.parametrize("args", [(), ("-q",), ("-v", "-o", "log_cli=true")], ids=["default", "quiet", "log_cli"])
def test_no_step_lines(bench: Bench, args: tuple[str, ...]) -> None:
    """Off a terminal at default verbosity, with `-q`, and with live logging, no step lines print."""
    bench.conftest(SLOW_RIG)
    bench.pytester.makepyfile(test_x=STEPS_TEST)
    result = bench.pytester.runpytest_subprocess(*args)
    result.assert_outcomes(passed=1)
    assert not [line for line in result.stdout.lines if line.startswith("    flash")]


def test_log_cli_shows_steps_as_records(bench: Bench) -> None:
    """With live logging, steps show as its records instead of step lines."""
    bench.conftest(SLOW_RIG)
    bench.pytester.makepyfile(test_x=STEPS_TEST)
    result = bench.pytester.runpytest_subprocess("-v", "-o", "log_cli=true")
    result.stdout.fnmatch_lines(["*INFO*flash blinky.elf*"])


def test_step_outside_a_test_only_logs(bench: Bench) -> None:
    """A step named at import, before any test runs, prints nothing and doesn't fail the run."""
    bench.conftest(SLOW_RIG)
    bench.pytester.makepyfile(test_x="from pytest_hwi import step\n\nstep('importing')\n\ndef test_x():\n    pass\n")
    result = bench.pytester.runpytest_subprocess("-v")
    result.assert_outcomes(passed=1)
    assert "importing" not in result.stdout.str()


def test_no_step_lines_under_xdist(bench: Bench) -> None:
    """Under pytest-xdist, steps run on the workers, which print no step lines; the run is otherwise unchanged."""
    pytest.importorskip("xdist")
    bench.conftest(SLOW_RIG, subdir="hwtests")
    (bench.path / "hwtests" / "test_x.py").write_text(STEPS_TEST)
    result = bench.pytester.runpytest_subprocess("-n", "2", "-v", "hwtests")
    result.assert_outcomes(passed=1)
    assert "flash blinky.elf" not in result.stdout.str()


def run_in_pty(bench: Bench, *args: str, columns: int = 100, timeout: float = 60) -> bytes:
    """Run pytest in `bench`'s directory on a pseudo-terminal `columns` wide and return everything it wrote."""
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, columns, 0, 0))
    env = {**os.environ, "TERM": "xterm", "COLUMNS": str(columns)}
    env.pop("PY_COLORS", None)
    env.pop("NO_COLOR", None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args],
        cwd=bench.path,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        close_fds=True,
    )
    os.close(slave)
    out = b""
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            try:
                data = os.read(master, 65536)
            except OSError:  # the child closed the terminal
                break
            if not data:
                break
            out += data
    finally:
        os.close(master)
        proc.kill() if proc.poll() is None else None
        proc.wait()
    return out


def without_live_line(out: bytes) -> bytes:
    """Remove the live line's draws and erases from a transcript."""
    return DRAW.sub(b"", out).replace(b"\x1b[K", b"")


def normalized(out: bytes) -> bytes:
    """Mask the run's duration, which differs between runs."""
    return re.sub(rb"in \d+\.\d+s", b"in Ns", out)


#: A test slow enough for the ticker to redraw its elapsed time.
SLOW_TEST = """
import time
from pytest_hwi import step

def test_x(board):
    step("flash blinky.elf")
    time.sleep(1.3)

def test_y(board):
    pass
"""


def test_live_line_is_drawn_and_erased(bench: Bench) -> None:
    """On a terminal, the live line shows the test, its rig and its step, is redrawn as time passes, and is erased
    before every write of pytest's, leaving the output pytest writes without it."""
    bench.conftest(SLOW_RIG)
    bench.pytester.makepyfile(test_x=SLOW_TEST)
    out = run_in_pty(bench)
    assert "▸ test_x · a · flash blinky.elf · 0s".encode() in out
    assert "▸ test_x · a · flash blinky.elf · 1s".encode() in out
    assert "▸ test_x · a · set up a, waiting up to 5s for it".encode() in out
    for draw in DRAW.finditer(out):
        assert out[draw.end() :].startswith(b"\x1b[K"), out[draw.end() : draw.end() + 40]
    plain = run_in_pty(bench, "-p", "no:hwi-progress")
    assert "▸".encode() not in plain
    assert normalized(without_live_line(out)) == normalized(plain)


def test_live_line_with_verbose(bench: Bench) -> None:
    """With `-v`, the live line follows the test's id or its last step line, without repeating them."""
    bench.conftest(SLOW_RIG)
    bench.pytester.makepyfile(test_x=SLOW_TEST)
    out = run_in_pty(bench, "-v")
    assert "test_x.py::test_x \x1b[K ▸ a · 0s".encode() in out
    assert "▸ a · bring up a · 0s".encode() in out
    assert "    flash blinky.elf\x1b[K ▸ 0s".encode() in out
    assert "\x1b[K ▸ 1s".encode() in out
    text = without_live_line(out).decode()
    assert re.search(r"    flash blinky\.elf\r\ntest_x\.py::test_x \x1b\[32mPASSED", text)


def test_live_line_fits_the_terminal(bench: Bench) -> None:
    """The live line is cut to the room left on the line, keeping its elapsed time."""
    bench.conftest(SLOW_RIG)
    bench.pytester.makepyfile(test_x=SLOW_TEST)
    out = run_in_pty(bench, columns=40)
    draws = [m.group().decode() for m in DRAW.finditer(out)]
    assert draws
    for draw in draws:
        text = draw[len("\x1b[K") : draw.rindex("\x1b[")]
        assert len("test_x.py ") + len(text) <= 39 or text.startswith(" ▸ test_y")
    assert any("…" in draw for draw in draws)


def test_live_line_keeps_the_step_over_the_name(bench: Bench) -> None:
    """When the line is short of room, the rig goes first, then the test's name is shortened, so the step's start
    stays on the line."""
    bench.conftest(SLOW_RIG)
    bench.pytester.makepyfile(
        test_x="import time\nfrom pytest_hwi import step\n\n"
        "def test_flash_and_wait_with_a_rather_long_name_for_a_test(board):\n"
        "    step('flash blinky.elf')\n    time.sleep(0.6)\n"
    )
    out = run_in_pty(bench, columns=60)
    draws = [m.group().decode() for m in DRAW.finditer(out)]
    assert any(re.search(r"▸ test_flash_\w+… · flash blinky\.elf · 0s", draw) for draw in draws)
    assert not any("· a ·" in draw and "flash blinky" in draw for draw in draws)


def test_a_short_live_line_cuts_no_separator(monkeypatch: pytest.MonkeyPatch) -> None:
    """At every width from the narrowest drawn line up, the line keeps its separators whole: it cuts the step, or
    leaves it out, rather than cutting into a separator."""
    display = progress.Progress(types.SimpleNamespace(get_verbosity=lambda *_: 0))  # type: ignore[arg-type]
    display.item = types.SimpleNamespace(name="test_flash_and_wait_with_a_rather_long_name")  # type: ignore[assignment]
    display.started = time.monotonic()
    monkeypatch.setattr(display, "_rigs", lambda: "a")
    monkeypatch.setattr(progress, "_current", "flash blinky.elf")
    for room in range(progress.MIN_WIDTH, 60):
        text = display._text(room)
        assert text is not None
        assert progress._columns(text) <= room
        assert re.fullmatch(r" ▸ test_flash_[^·…]*…( · [^·…]+…?)? · 0s| ▸ [^·]+ · flash blinky\.elf · 0s", text), room


def test_live_line_stays_out_of_captured_output(bench: Bench) -> None:
    """A failing test's captured stdout holds what the test printed, not the live line."""
    bench.conftest(SLOW_RIG)
    bench.pytester.makepyfile(
        test_x="from pytest_hwi import step\n\ndef test_x(board):\n    step('s')\n    print('hello')\n    1/0\n"
    )
    out = run_in_pty(bench).decode()
    captured = out[out.index("Captured stdout call") :]
    captured = captured[: captured.index("Captured log")]
    assert "hello" in captured
    assert "▸" not in captured


@pytest.mark.parametrize(
    "args",
    [("-s",), ("--capture=sys",), ("--capture=tee-sys",), ("-q",), ("-o", "log_cli=true"), ("--hwi-check",)],
)
def test_no_live_line(bench: Bench, args: tuple[str, ...]) -> None:
    """Capture other than fd, `-q`, live logging and `--hwi-check` turn the live line off."""
    bench.conftest(SLOW_RIG)
    bench.pytester.makepyfile(test_x=SLOW_TEST.replace("1.3", "0"))
    out = run_in_pty(bench, *args)
    assert b"test" in out
    assert "▸".encode() not in out


def test_no_live_line_without_rig_tests(bench: Bench) -> None:
    """A run with no rig tests draws no live line."""
    bench.pytester.makepyfile(test_x="from pytest_hwi import step\n\ndef test_x():\n    step('s')\n")
    out = run_in_pty(bench)
    assert b"1 passed" in out
    assert "▸".encode() not in out


def test_no_live_line_under_xdist(bench: Bench) -> None:
    """A pytest-xdist run draws no live line."""
    pytest.importorskip("xdist")
    bench.conftest(SLOW_RIG, subdir="hwtests")
    (bench.path / "hwtests" / "test_x.py").write_text(SLOW_TEST.replace("1.3", "0"))
    out = run_in_pty(bench, "-n", "2", "hwtests")
    assert b"2 passed" in out
    assert "▸".encode() not in out


def test_live_line_is_one_line_of_known_width(bench: Bench) -> None:
    """Control characters in a step are drawn as spaces and wide characters count as two columns, so the cursor
    moves back exactly over the live line."""
    bench.conftest(SLOW_RIG)
    bench.pytester.makepyfile(
        test_x="import time\nfrom pytest_hwi import step\n\ndef test_x(board):\n"
        "    step('one\\ntwo')\n    time.sleep(0.6)\n    step('done \\u2705')\n    time.sleep(0.6)\n"
    )
    out = run_in_pty(bench)
    draws = [m.group().decode() for m in DRAW.finditer(out)]
    assert any("one two" in draw for draw in draws)
    assert any("done ✅" in draw for draw in draws)
    for draw in draws:
        text = draw[len("\x1b[K") : draw.rindex("\x1b[")]
        back = int(draw[draw.rindex("\x1b[") + 2 : -1])
        assert "\n" not in text and "\r" not in text
        assert back == len(text) + text.count("✅")


def test_live_line_leaves_out_a_dashed_rig_its_id_names(bench: Bench) -> None:
    """A parametrized rig fixture's id names the rig, even when the rig's name has a dash, so the line doesn't
    repeat it."""
    bench.conftest(
        "a = FileRig('nrf-a', settle_s=5, connects_on_setup=True, setup_delay=0.1)\n"
        "b = FileRig('nrf-b', settle_s=5, connects_on_setup=True, setup_delay=0.1)\n"
        "board = rig_fixture(a, b)\n"
    )
    bench.pytester.makepyfile(test_x=SLOW_TEST.replace("1.3", "0.6"))
    out = run_in_pty(bench).decode()
    assert "▸ test_x[nrf-a] · flash blinky.elf" in out
    assert "· nrf-a ·" not in out
