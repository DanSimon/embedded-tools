"""Which bench board a spec's firmware goes to, and the lease on it. Only boards whose spec in probectl's inventory
is the build's, and that have every tag the build asks for, are ever flashed, and each must have the spec's chip; the
choice touches no hardware and takes no lock, so it can come before the build, and the lease after it."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field

from edeploy.errors import Busy, EdeployError
from probectl import Bench, BenchError, Board, BoardTarget, Holder, NotFound, OnWait, describe_holder
from probectl import Busy as ProbectlBusy


def _tagged(tags: frozenset[str]) -> str:
    return f" tagged {', '.join(sorted(tags))}" if tags else ""


def set_command(spec: str | None = None, tags: Iterable[str] = (), board: str = "BOARD") -> str:
    """The probectl command that gives `board` the spec `spec` and the tags `tags`."""
    options = ([f"--spec {spec}"] if spec else []) + [f"--tag {tag}" for tag in sorted(tags)]
    return f"probectl board set {board} {' '.join(options)}"


@dataclass(frozen=True)
class Candidate:
    """A board with the spec on a present probe: the board, its port's name (`swd4.0`), and who holds that port right now
    (None: it's free)."""

    board: Board
    port: str
    holder: Holder | None


@dataclass(frozen=True)
class Leased:
    """The board firmware goes to, the probe-rs selector of its port, and the variables a command run on it gets
    (`PROBECTL_BOARD`, …; empty under a caller's lease, whose variables are inherited)."""

    board: Board
    selector: str
    env: dict[str, str] = field(default_factory=dict)


Ask = Callable[[list[Candidate]], Candidate]
"""How a person picks one of several candidates."""


def _same_chip(a: str, b: str) -> bool:
    return a.casefold() == b.casefold()


def check_board(board: Board, spec: str, chip: str, tags: Iterable[str] = ()) -> Board:
    """Return `board` if it has the spec `spec`, the spec's chip and every tag in `tags`; else raise the
    `EdeployError` saying what it lacks."""
    if board.spec != spec:
        has = f"has the spec {board.spec}" if board.spec else "has no spec"
        raise EdeployError(
            f"board {board.name} {has}, not {spec}: edeploy flashes only boards with the build's spec. If it is "
            f"wired as the spec says, set it: {set_command(spec, board=board.name)}"
        )
    if not _same_chip(board.chip, chip):
        raise EdeployError(
            f"board {board.name} has the spec {spec}, but its chip is {board.chip} and the spec's probe.chip is "
            f"{chip}: fix the board's spec (probectl board set {board.name} --spec …) or the spec"
        )
    missing = frozenset(tags) - board.tags
    if missing:
        raise EdeployError(
            f"board {board.name} isn't{_tagged(missing)}: edeploy flashes only boards with every tag the build asks "
            f"for. Tag it: {set_command(tags=missing, board=board.name)}"
        )
    return board


def _present_probes(bench: Bench) -> dict[str, bool]:
    return {p.name: not p.manual and bench.is_present(p) for p in bench.probes()}


def _why_not(board: Board, manual: set[str]) -> str:
    if board.placement is None:
        return f"{board.name} isn't placed on a probe"
    if board.placement.probe in manual:
        return f"{board.name} is on {board.placement.port_name}, a manual probe"
    return f"{board.name} is on {board.placement.port_name}, whose probe isn't on USB"


def candidates(bench: Bench, spec: str, chip: str, tags: Iterable[str] = ()) -> list[Candidate]:
    """Return the boards with the spec `spec` and every tag in `tags`, on present, non-manual probes, by name.

    Every board with the spec must have `chip`. None is an error naming the boards that can't be used and why, and the
    command that sets a board's spec and tags. Touches no hardware and takes no lock.
    """
    wanted = frozenset(tags)
    with_spec = [b for b in bench.boards() if b.spec == spec]
    for board in with_spec:
        check_board(board, spec, chip)
    tagged = [b for b in with_spec if wanted <= b.tags]
    present = _present_probes(bench)
    manual = {p.name for p in bench.probes() if p.manual}
    found = [
        Candidate(board, board.placement.port_name, bench.holder_of(board.placement.lock))
        for board in tagged
        if board.placement is not None and present.get(board.placement.probe, False)
    ]
    if found:
        return found
    text = f"no board with the spec {spec}{_tagged(wanted)} is on a probe that's on USB"
    if tagged:
        text += f" ({'; '.join(_why_not(b, manual) for b in tagged)})"
    elif with_spec:
        text += f" ({', '.join(b.name for b in with_spec)} {'has' if len(with_spec) == 1 else 'have'} the spec)"
    if bench.probe_rs_error:
        text += f". Listing probes failed: {bench.probe_rs_error}"
    raise EdeployError(f"{text}. Set a board wired as the spec says: {set_command(spec, wanted)}")


def named(bench: Bench, name: str, spec: str, chip: str, tags: Iterable[str] = ()) -> Candidate:
    """Return the board called `name` as a candidate: it must have the spec, its chip and every tag in `tags`, and
    be on a present probe."""
    try:
        board = bench.inventory.board(name)
    except NotFound as e:
        raise EdeployError(str(e)) from None
    check_board(board, spec, chip, tags)
    if board.placement is None or not _present_probes(bench).get(board.placement.probe, False):
        manual = {p.name for p in bench.probes() if p.manual}
        raise EdeployError(f"can't use board {name}: {_why_not(board, manual)}")
    return Candidate(board, board.placement.port_name, bench.holder_of(board.placement.lock))


def choose(found: list[Candidate], ask: Ask | None = None) -> Candidate:
    """The one candidate, or the one `ask` picks among several. Several and no `ask` is an error listing them."""
    if not found:
        raise EdeployError("no board to choose from")
    if len(found) == 1:
        return found[0]
    if ask is None:
        names = ", ".join(c.board.name for c in found)
        raise EdeployError(f"several boards fit ({names}): name one with --board")
    return ask(found)


def borrowed(
    bench: Bench, spec: str, chip: str, tags: Iterable[str] = (), environ: Mapping[str, str] | None = None
) -> Leased | None:
    """The board of a lease the caller holds (`PROBECTL_PORT` is set, as under `probectl run`), checked like any
    other; None if there is no such lease. Takes no lock."""
    env = os.environ if environ is None else environ
    port = env.get("PROBECTL_PORT")
    if not port:
        return None
    selector = env.get("PROBE_RS_PROBE")
    if not selector:
        raise EdeployError(f"running under a lease of {port}, but PROBE_RS_PROBE isn't set")
    name = env.get("PROBECTL_BOARD")
    if not name:
        raise EdeployError(
            f"running under a lease of port {port} with no board recorded on it: edeploy flashes only a board with "
            f"the spec {spec}. Lease the board instead (probectl run --board NAME -- …)"
        )
    try:
        board = bench.inventory.board(name)
    except NotFound as e:
        raise EdeployError(f"the leased board: {e}") from None
    return Leased(check_board(board, spec, chip, tags), selector)


@contextmanager
def leased(
    bench: Bench, board: Board, holder: Holder, *, wait: bool = False, on_wait: OnWait | None = None
) -> Iterator[Leased]:
    """Hold the lease on `board`'s port for the `with` block. Held by someone else: `Busy`, unless `wait`."""
    try:
        lease = bench.lease([BoardTarget(board.name)], holder, wait=wait, on_wait=on_wait)
    except ProbectlBusy as e:
        who = describe_holder(e.holders[0][1] if e.holders else None)
        where = f" ({board.placement.port_name})" if board.placement is not None else ""
        raise Busy(f"board {board.name}{where} is in use by {who}") from None
    except BenchError as e:
        raise EdeployError(str(e)) from None
    with lease:
        pick = lease.pick()
        try:
            got = Leased(pick.board or board, pick.selector, pick.env())
        except BenchError as e:
            raise EdeployError(str(e)) from None
        yield got
