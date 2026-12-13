"""Rigs (hardware setups tests use), `rig_fixture`, which turns rigs into pytest fixtures, and the rig check."""

from __future__ import annotations

import re
import time
import warnings
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Generic, TypeVar

import pytest

from pytest_hwi._state import RIGS_ATTR, STATE_KEY, SessionState
from pytest_hwi.progress import _phase, _status

if TYPE_CHECKING:
    from probectl import Lease, Resource

T = TypeVar("T")

#: What a rig name may contain. Names are parametrize IDs, lock names and status suffixes, and a lock name can't
#: start with a dot.
NAME_RE = re.compile(r"[A-Za-z0-9_+\-][A-Za-z0-9_.+\-]*")
#: Names with a meaning of their own in `--hwi-rigs`.
RESERVED_NAMES = frozenset({"none", "?"})
#: How often `detect` is polled while a rig settles, in seconds.
POLL_S = 0.1

#: Every rig a `rig_fixture` has registered in this process, by name.
_registry: dict[str, Rig[Any]] = {}


class RigNotDetected(Exception):
    """A rig the run selected isn't connected, even after `setup` and its settle time."""

    def __init__(self, text: str, reason: str = "") -> None:
        super().__init__(text)
        #: Why, without the rig's name or a selection hint: `detect`'s error and the settle time.
        self.reason = reason


class RigUnavailable(Exception):
    """A rig the run selected isn't on this machine (its `available()` is False), so it got no lease."""


class RigCheckFailed(Exception):
    """A rig failed its once-per-session `verify` earlier in the session."""


class Rig(ABC, Generic[T]):
    """One piece of hardware tests use, such as a board on a probe.

    Subclasses implement `detect` and `open`, and can override `setup` and `close`. For bench hardware
    (probectl), they can also override `resources`, `available`, `unavailable_reason`, `leased`, `verify` and `where`;
    `BenchRig` does that for a board or probe found by its spec's facts and its tags.
    The constructor runs on import (including `--collect-only` and CI), so it must not touch hardware.
    """

    def __init__(self, name: str, *, description: str = "", settle_s: float = 5.0) -> None:
        if not NAME_RE.fullmatch(name) or name in RESERVED_NAMES:
            raise ValueError(
                f"invalid rig name {name!r}: use letters, digits and _.+-, not starting with '.', and not 'none'"
            )
        if settle_s < 0:
            raise ValueError("settle_s must not be negative")
        self.name = name
        self.description = description
        self.settle_s = settle_s

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name}>"

    @abstractmethod
    def detect(self) -> bool:
        """Return whether this rig is connected and ready right now. Runs before every test that uses it."""

    def setup(self) -> None:
        """Bring the rig up from software (select a probe port, switch a relay). Called when `detect` fails."""

    @abstractmethod
    def open(self) -> T:
        """Return the value the test receives."""

    def close(self, value: T) -> None:
        """Clean up after a test, pass or fail."""

    def resources(self) -> list[Resource]:
        """What to lease for the session along with the rig's own lock: probectl targets or lock names.

        Taken at session start in one sorted pass with every rig lock. Must not touch hardware.
        """
        return []

    def available(self) -> bool | None:
        """Whether this machine has the rig, or None if the rig can't tell. Must not touch any target.

        With neither `--hwi-rigs` nor `HWI_RIGS` set, rigs that return False are deselected.
        """
        return None

    def unavailable_reason(self) -> str | None:
        """Why `available()` is False, for the error of a test that selected the rig anyway; None for the default."""
        return None

    def leased(self, lease: Lease | None) -> None:
        """Receive the session's lease once it's taken (see `resources`), and None once it's released."""

    def verify(self) -> None:
        """Check the rig is the hardware the run expects. Called once per session, before its first `open`.

        Raise to fail the test; later tests on the rig then fail too, without checking again.
        """

    def where(self) -> str | None:
        """Describe where this machine has the rig, for `--hwi-rigs '?'`, or None to show nothing."""
        return None


def registered_rigs() -> dict[str, Rig[Any]]:
    """Return the rigs registered so far, by name."""
    return dict(_registry)


def clear_registry() -> None:
    """Forget every registered rig (at the end of a pytest session)."""
    _registry.clear()


def _register(rig: Rig[Any]) -> None:
    """Register `rig` under its name. Registering it again is fine; another rig with its name raises `ValueError`."""
    existing = _registry.setdefault(rig.name, rig)
    if existing is not rig:
        raise ValueError(
            f"two rigs are called {rig.name}: {existing!r} and {rig!r}. A rig name means one rig in a session: "
            "give one of them another name, or pass the same rig object to both rig_fixture calls"
        )


def _try_detect(rig: Rig[Any]) -> tuple[bool, str]:
    """Run `detect`, turning an exception into "not detected" plus its message."""
    try:
        return bool(rig.detect()), ""
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


#: Appended to a not-detected error when every rig was selected by default.
DEFAULT_SELECTION_HINT = (
    "; every rig is selected because neither --hwi-rigs nor HWI_RIGS is set: name only the rigs this machine has"
)


def _not_detected(rig: Rig[Any], state: SessionState, message: str, suffix: str = "") -> RigNotDetected:
    text = f"rig {rig.name} not detected"
    if message:
        text += f" ({message})"
    text += suffix
    if state.default_selection and state.availability.get(rig.name) is None:
        text += DEFAULT_SELECTION_HINT
    return RigNotDetected(text, f"{message}{suffix}".strip("; "))


def bring_up(rig: Rig[Any], state: SessionState) -> None:
    """Make sure `rig` is detected: detect, else setup and poll detect for up to `settle_s`."""
    _status(f"bring up {rig.name}")
    ok, message = _try_detect(rig)
    if ok:
        return
    if rig.name in state.timed_out:
        raise _not_detected(rig, state, message, "; it already timed out earlier in this session")
    _phase(f"set up {rig.name}, waiting up to {rig.settle_s:g}s for it", printed=True)
    rig.setup()
    deadline = time.monotonic() + rig.settle_s
    while True:
        ok, message = _try_detect(rig)
        if ok:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            state.timed_out.add(rig.name)
            raise _not_detected(rig, state, message, f" after setup and {rig.settle_s:g}s settle time")
        time.sleep(min(POLL_S, remaining))


def try_bring_up(rig: Rig[Any], state: SessionState) -> str | None:
    """Bring `rig` up as its first test would: None if it's detected, else why not.

    Raises only what would stop a run: `pytest.exit`, KeyboardInterrupt and the like.
    """
    try:
        bring_up(rig, state)
    except RigNotDetected as e:
        return e.reason
    except pytest.exit.Exception:
        raise
    except pytest.skip.Exception as e:
        return f"setup skipped the test ({e})"
    except (Exception, pytest.fail.Exception) as e:
        return f"setup failed ({type(e).__name__}: {e})"
    return None


def _verify_once(rig: Rig[Any], state: SessionState) -> None:
    """Run `rig.verify` the first time the session uses `rig`; repeat a failure without checking again."""
    if rig.name in state.verified:
        failure = state.verified[rig.name]
        if failure is not None:
            raise RigCheckFailed(f"rig {rig.name} failed its check earlier in this session: {failure}")
        return
    if type(rig).verify is not Rig.verify:
        _phase(f"verify {rig.name}", printed=True)
    try:
        rig.verify()
    except Exception as e:
        state.verified[rig.name] = str(e) or type(e).__name__
        raise
    state.verified[rig.name] = None


@dataclass
class CheckOutcome:
    """What checking one rig found: whether it's ready and, if not, why."""

    ready: bool
    #: Why the rig isn't ready, or empty if it is.
    problem: str = ""
    #: Warnings `verify` gave, such as a device ID it couldn't read.
    warned: list[warnings.WarningMessage] = field(default_factory=list)


def check(rig: Rig[Any], state: SessionState) -> CheckOutcome:
    """Bring `rig` up and verify it, as its first test would, without `open` or `close`.

    Raises only what would stop a normal run too: `pytest.exit`, KeyboardInterrupt and the like. An error or a
    `pytest.fail` / `pytest.skip` from a hook makes the rig not ready.
    """
    try:
        bring_up(rig, state)
    except RigNotDetected as e:
        return CheckOutcome(False, str(e).removeprefix(f"rig {rig.name} "))
    except pytest.exit.Exception:
        raise
    except pytest.skip.Exception as e:
        return CheckOutcome(False, f"setup skipped the test ({e})")
    except (Exception, pytest.fail.Exception) as e:  # setup raised
        return CheckOutcome(False, f"setup failed ({type(e).__name__}: {e})")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            _verify_once(rig, state)
        except pytest.exit.Exception:
            raise
        except pytest.skip.Exception as e:
            return CheckOutcome(False, f"its check skipped the test ({e})")
        except (Exception, pytest.fail.Exception) as e:
            return CheckOutcome(False, f"failed its check ({type(e).__name__}: {e})")
    return CheckOutcome(True, warned=list(caught))


def _use(rig: Rig[T], config: pytest.Config) -> Iterator[T]:
    """Bring up `rig`, hand its value to the test, and close it afterwards."""
    state = config.stash.get(STATE_KEY, None)
    if state is None or rig.name not in state.locked:
        raise RuntimeError(
            f"rig {rig.name} isn't locked by this session: pytest-hwi only locks rigs it sees at collection, "
            "so request the rig fixture as a test argument or fixture dependency, not through getfixturevalue"
        )
    if rig.name in state.unavailable:
        raise RigUnavailable(f"rig {rig.name}'s hardware wasn't leased: {state.unavailable[rig.name]}")
    bring_up(rig, state)
    _verify_once(rig, state)
    _phase(f"open {rig.name}", printed=False)
    value = rig.open()
    try:
        yield value
    finally:
        _phase(f"close {rig.name}", printed=False)
        rig.close(value)


def rig_fixture(*rigs: Rig[Any]) -> Any:
    """Return a function-scoped fixture for `rigs`, named after the variable it's assigned to.

    One rig gives a plain fixture. Several give a fixture parametrized over them, with the rig names as IDs.
    """
    if not rigs:
        raise TypeError("rig_fixture needs at least one rig")
    for rig in rigs:
        if not isinstance(rig, Rig):
            raise TypeError(f"rig_fixture takes Rig objects, not {rig!r}")
    by_name = {rig.name: rig for rig in rigs}
    if len(by_name) != len(rigs):
        raise ValueError("rig_fixture got two rigs with the same name")
    for rig in rigs:
        _register(rig)

    if len(rigs) == 1:
        (only,) = rigs

        def single(request: pytest.FixtureRequest) -> Iterator[Any]:
            yield from _use(only, request.config)

        func: Callable[..., Iterator[Any]] = single
    else:

        def multi(request: pytest.FixtureRequest) -> Iterator[Any]:
            name = request.param
            if name not in by_name:
                raise ValueError(f"unknown rig {name!r} for this fixture: expected one of {', '.join(by_name)}")
            yield from _use(by_name[name], request.config)

        func = multi

    setattr(func, RIGS_ATTR, rigs)
    if len(rigs) == 1:
        return pytest.fixture(func)
    names = list(by_name)
    return pytest.fixture(params=names, ids=names)(func)
