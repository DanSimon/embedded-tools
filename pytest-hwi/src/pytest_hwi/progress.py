"""Progress output: `step`, which names what a test is doing, the live status line that shows the running test and
its step on a terminal, and the step lines `-v` prints. See docs/guide.md, "Progress output"."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import sys
import threading
import time
import unicodedata
from collections.abc import Generator
from typing import Any

import pytest

#: The logger steps are recorded on.
logger = logging.getLogger("pytest_hwi.steps")

#: Columns left on the line below which the live line isn't drawn.
MIN_WIDTH = 20
#: Columns a test's name is shortened to, at least, before the live line cuts its step.
MIN_NAME = 12
#: How often the live line's elapsed time is checked, in seconds; it's redrawn only when its text changes.
TICK_S = 0.25
#: How far a step line is indented under its test.
INDENT = "    "

#: Clear from the cursor to the end of the line.
_CLEAR = "\x1b[K"
#: Characters that move the cursor or start an escape sequence when written: C0 and C1 controls, and DEL.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")

#: Guards `_current`, `_generation` and everything the display draws.
_lock = threading.RLock()
#: The step the running test is on, or None.
_current: str | None = None
#: Counts phase resets, so a `Step` that ends after its phase doesn't restore a step from it.
_generation = 0
#: The session's display, while one runs.
_display: Progress | None = None


class Step:
    """A step `step` started. As a context manager, it ends with the block, and the step before it is shown again."""

    def __init__(self, previous: str | None, generation: int) -> None:
        self._previous = previous
        self._generation = generation

    def __enter__(self) -> Step:
        return self

    def __exit__(self, *exc_info: object) -> None:
        global _current
        with _lock:
            if self._generation != _generation:
                return
            _current = self._previous
        _changed(None)


def step(text: str) -> Step:
    """Name what the current test is doing until its next step or the end of the test phase.

    Logs `text` at INFO on the `pytest_hwi.steps` logger, shows it on the live line and prints it with `-v`. Returns a
    `Step`, which can be used as a context manager. Never raises because of the display.
    """
    return _begin(text, log=True, printed=True)


def _phase(text: str, *, printed: bool) -> None:
    """Start one of pytest-hwi's own steps, logged, and printed with `-v` if `printed`."""
    _begin(text, log=True, printed=printed)


def _status(text: str) -> None:
    """Show `text` as the current step on the live line only, without logging or printing it."""
    _begin(text, log=False, printed=False)


def _begin(text: str, *, log: bool, printed: bool) -> Step:
    global _current
    if log:
        # 1 is _begin, 2 its caller in this module, 3 the code naming the step.
        logger.info(text, stacklevel=3)
    with _lock:
        previous, _current = _current, text
        generation = _generation
    _changed(text if printed else None)
    return Step(previous, generation)


def _reset(text: str | None = None) -> None:
    """Start a test phase on `text`, ending the steps of the one before."""
    global _current, _generation
    with _lock:
        _current = text
        _generation += 1
    _changed(None)


def _changed(printed: str | None) -> None:
    display = _display
    if display is None:
        return
    # Hardware code calls step(): output problems mustn't fail it.
    with contextlib.suppress(Exception):
        display.changed(printed)


def _log_cli(config: pytest.Config) -> bool:
    """Whether pytest's live logging is on, which writes to the terminal while tests run."""
    return config.getoption("log_cli_level", None) is not None or bool(config.getini("log_cli"))


def _verbosity(config: pytest.Config) -> int:
    kind = getattr(pytest.Config, "VERBOSITY_TEST_CASES", None)
    return config.get_verbosity(kind) if kind is not None else config.get_verbosity()


def _columns(text: str) -> int:
    """Return how many terminal columns `text` takes: two for a wide character, none for a combining one."""
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _elapsed(seconds: float) -> str:
    s = int(seconds)
    return f"{s}s" if s < 60 else f"{s // 60}m{s % 60:02d}s"


class Progress:
    """Hooks that track the running test and show its steps: the live line and the `-v` step lines.

    The live line is drawn after what pytest has written on the current line, with the cursor moved back to where it
    started, and cleared before pytest writes again. During a test it goes to a duplicate of the terminal's
    descriptor, since fd capture redirects the one the reporter writes to.
    """

    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.reporter: Any = None
        #: A duplicate of the reporter's descriptor, taken while capture is suspended; None if it has none.
        self.fd: int | None = None
        #: Whether the step lines go to `fd` (fd capture) rather than through the reporter.
        self.lines_to_fd = False
        #: Whether `-v` step lines are printed.
        self.lines = False
        #: Whether the live line is on; set once collection shows the run has rig tests.
        self.live = False
        self.arrow, self.dot, self.ellipsis = "▸", "·", "…"
        self.encoding = "utf-8"
        self._set_level = False
        self._stop = threading.Event()
        self._ticker: threading.Thread | None = None
        #: The running test, from its `logstart` to its `logfinish`.
        self.item: pytest.Item | None = None
        self.nodeid = ""
        self.started = 0.0
        #: Whether the live line may be drawn now: the test is running, between pytest's writes.
        self.shown = False
        #: The live line on the terminal, or None.
        self.drawn: str | None = None
        #: The terminal's width and the cursor's column, read while pytest isn't writing.
        self.width = 80
        self.column = 0
        #: The last step line printed for the running test.
        self.printed_last: str | None = None

    def pytest_configure(self, config: pytest.Config) -> None:
        """Let step records through to pytest's log capture, unless the user set the steps logger's level."""
        if logger.level == logging.NOTSET:
            logger.setLevel(logging.INFO)
            self._set_level = True

    def pytest_unconfigure(self, config: pytest.Config) -> None:
        """Stop the display and undo the logger level."""
        global _display
        self.disable_live()
        with _lock:
            if _display is self:
                _display = None
        if self.fd is not None:
            with contextlib.suppress(OSError):
                os.close(self.fd)
            self.fd = None
        if self._set_level:
            logger.setLevel(logging.NOTSET)
            self._set_level = False

    def pytest_sessionstart(self, session: pytest.Session) -> None:
        """Take the terminal's descriptor and decide whether `-v` prints step lines."""
        global _display
        config = self.config
        self.reporter = config.pluginmanager.get_plugin("terminalreporter")
        if self.reporter is None or hasattr(config, "workerinput") or config.pluginmanager.hasplugin("dsession"):
            return
        capture = config.getoption("capture", "fd")
        if capture == "fd":
            try:
                self.fd = os.dup(sys.stdout.fileno())
            except (AttributeError, OSError, ValueError):
                self.fd = None  # a stream without a descriptor, which fd capture doesn't redirect
            self.lines_to_fd = self.fd is not None
        self.encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        try:
            "▸·…".encode(self.encoding)
        except (LookupError, UnicodeEncodeError):
            self.arrow, self.dot, self.ellipsis = ">", "-", "..."
        self.lines = _verbosity(config) > 0 and not _log_cli(config)
        with _lock:
            _display = self

    def can_go_live(self) -> bool:
        """Whether this session's terminal and options allow the live line."""
        config = self.config
        return (
            self.fd is not None
            and self.lines_to_fd
            and os.isatty(self.fd)
            and os.environ.get("TERM") != "dumb"
            and _verbosity(config) >= 0
            and not _log_cli(config)
        )

    def enable_live(self) -> None:
        """Turn on the live line and its ticker."""
        if self.live or not self.can_go_live():
            return
        self.live = True
        self._stop.clear()
        self._ticker = threading.Thread(target=self._tick, name="pytest-hwi-progress", daemon=True)
        self._ticker.start()

    def disable_live(self) -> None:
        """Clear and turn off the live line, and stop its ticker."""
        self.hide()
        self.live = False
        self._stop.set()
        if self._ticker is not None:
            self._ticker.join(timeout=2 * TICK_S)
            self._ticker = None

    def _tick(self) -> None:
        while not self._stop.wait(TICK_S):
            with _lock, contextlib.suppress(Exception):
                self._draw()

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None, Any, Any]:
        """Note the test being run, for its `logstart`."""
        self.item = item
        try:
            return (yield)
        finally:
            self.item = None

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_logstart(self, nodeid: str, location: tuple[str, int | None, str]) -> Generator[None, Any, Any]:
        """Start showing the test once pytest has written its line."""
        result = yield
        with _lock:
            self.nodeid = nodeid
            self.started = time.monotonic()
            self.printed_last = None
        self._resume()
        return result

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item: pytest.Item) -> None:
        """Start the setup phase with no step."""
        _reset()

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_call(self, item: pytest.Item) -> None:
        """Show `run` until the test names a step."""
        _reset("run")

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_teardown(self, item: pytest.Item, nextitem: pytest.Item | None) -> None:
        """Start the teardown phase with no step."""
        _reset()

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_logreport(self, report: pytest.TestReport) -> Generator[None, Any, Any]:
        """Clear the live line while pytest writes a report, and redraw it while the test still runs."""
        self.hide()
        try:
            return (yield)
        finally:
            if report.when != "teardown" and self.nodeid == report.nodeid:
                self._resume()

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_logfinish(self, nodeid: str, location: tuple[str, int | None, str]) -> Generator[None, Any, Any]:
        """Stop showing the test before pytest writes its progress."""
        self.hide()
        with _lock:
            self.nodeid = ""
        _reset()
        return (yield)

    @pytest.hookimpl(tryfirst=True)
    def pytest_keyboard_interrupt(self, excinfo: pytest.ExceptionInfo[BaseException]) -> None:
        """Clear the live line before pytest reports the interruption."""
        self.disable_live()

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        """Clear the live line before pytest's summary."""
        self.disable_live()

    def hide(self) -> None:
        """Clear the live line and keep it off until the next `_resume`."""
        with _lock:
            self.shown = False
            with contextlib.suppress(Exception):
                self._erase()

    def _resume(self) -> None:
        """Draw the live line again after pytest wrote, reading the line's width while capture is suspended."""
        with _lock:
            if not self.live or not self.nodeid:
                return
            try:
                writer = self.config.get_terminal_writer()
                self.width = writer.fullwidth
                self.column = writer.width_of_current_line
            except Exception:
                return
            self.shown = True
            with contextlib.suppress(Exception):
                self._draw()

    def changed(self, printed: str | None) -> None:
        """Show the new current step, printing `printed` as a step line with `-v`."""
        with _lock:
            if not self.nodeid:
                return
            if printed is not None and self.lines:
                self._erase()
                self._print_line(printed)
            self._draw()

    def _print_line(self, text: str) -> None:
        line = INDENT + _CONTROL.sub(" ", text)
        if self.lines_to_fd:
            self._write("\n" + line)
        else:
            # A space after it, as pytest leaves after a test's id, so the test's own output doesn't run into it.
            self.reporter.write("\n" + line + " ", flush=True)
        # pytest writes the test's id again before its outcome when `currentfspath` doesn't name the test.
        self.reporter.currentfspath = None
        self.column = _columns(line)
        self.printed_last = text

    def _text(self, room: int) -> str | None:
        """Return the live line for `room` columns, or None if it doesn't fit.

        A line that doesn't fit loses the rig first, then shortens the test's name, then cuts the step: the step is
        what the line is for.
        """
        if room < MIN_WIDTH:
            return None
        verbose = _verbosity(self.config) > 0
        name = self.item.name if not verbose and self.item is not None else ""
        rigs = self._rigs() if self.printed_last is None else ""
        current = _current if _current is not None and _current != self.printed_last else ""
        name, rigs, current = (_CONTROL.sub(" ", s) for s in (name, rigs, current))
        elapsed = _elapsed(time.monotonic() - self.started)
        line = self._line(elapsed, name, rigs, current)
        if _columns(line) <= room:
            return line
        line = self._line(elapsed, name, current)
        if _columns(line) <= room:
            return line
        if name and current:
            over = _columns(line) - room
            name = self._cut(name, max(MIN_NAME, _columns(name) - over))
            line = self._line(elapsed, name, current)
            if _columns(line) <= room:
                return line
            # Cut the step to the columns left, or leave it out if not one of its characters fits.
            left = room - (_columns(line) - _columns(current))
            if left > _columns(self.ellipsis):
                return self._line(elapsed, name, self._cut(current, left))
            current = ""
        parts = [p for p in (name, current) if p]
        head = f" {self.arrow} " + f" {self.dot} ".join(parts)
        tail = (f" {self.dot} " if parts else "") + elapsed
        if room - _columns(tail) - _columns(self.ellipsis) < _columns(f" {self.arrow} "):
            return None
        return self._cut(head, room - _columns(tail)) + tail

    def _line(self, elapsed: str, *parts: str) -> str:
        return f" {self.arrow} " + f" {self.dot} ".join([p for p in parts if p] + [elapsed])

    def _cut(self, text: str, columns: int) -> str:
        """Return `text` cut to `columns` columns, ending in an ellipsis if it was cut."""
        if _columns(text) <= columns:
            return text
        keep = columns - _columns(self.ellipsis)
        while text and _columns(text) > keep:
            text = text[:-1]
        return text + self.ellipsis

    def _rigs(self) -> str:
        """Name the test's rigs that its id doesn't already name."""
        from pytest_hwi.collection import item_rigs

        item = self.item
        if item is None:
            return ""
        callspec = getattr(item, "callspec", None)
        # pytest joins a test's parameter ids with "-", and a rig's name can have one too.
        in_id = f"-{callspec.id}-" if callspec is not None else ""
        return ", ".join(sorted(rig for rig in item_rigs(item) if f"-{rig}-" not in in_id))

    def _draw(self) -> None:
        if not (self.live and self.shown and self.nodeid):
            return
        # One column spare: a line that reaches the edge leaves the cursor somewhere terminals disagree on.
        text = self._text(self.width - self.column - 1)
        if text is None:
            self._erase()
        elif text != self.drawn:
            self._write(f"{_CLEAR}{text}\x1b[{_columns(text)}D")
            self.drawn = text

    def _erase(self) -> None:
        if self.drawn is not None:
            self.drawn = None
            self._write(_CLEAR)

    def _write(self, text: str) -> None:
        if self.fd is None:
            return
        data = text.encode(self.encoding, errors="replace")
        while data:
            n = os.write(self.fd, data)
            data = data[n:]
