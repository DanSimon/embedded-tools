"""Which bench board a spec's firmware goes to, and the lease on it. Only boards a person labelled `<project>=<spec>`
in probectl's inventory are ever flashed, and each must have the spec's chip; the choice touches no hardware and
takes no lock, so it can come before the build, and the lease after it."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field

from edeploy.errors import Busy, EdeployError
from probectl import Bench, BenchError, Board, BoardTarget, Holder, NotFound, OnWait, describe_holder
from probectl import Busy as ProbectlBusy


def label(project: str, spec: str) -> str:
    """The probectl label that says a board is wired as `spec` describes: `<project>=<spec>`."""
    return f"{project}={spec}"


def label_command(project: str, spec: str, board: str = "BOARD") -> str:
    """The probectl command that labels `board` for `spec`."""
    return f"probectl board set {board} --profile {label(project, spec)}"


@dataclass(frozen=True)
class Candidate:
    """A labelled board on a present probe: the board, its port's name (`swd4.0`), and who holds that port right now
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


def check_board(board: Board, project: str, spec: str, chip: str) -> Board:
    """`board`, if it carries the spec's label and has its chip; else the error saying which it lacks."""
    wanted = label(project, spec)
    if board.profiles.get(project) != spec:
        have = board.profiles.get(project)
        has = f"is labelled {label(project, have)}" if have else f"has no {project}= label"
        raise EdeployError(
            f"board {board.name} {has}, not {wanted}: edeploy flashes only boards labelled for the spec. If it is "
            f"wired as the spec says, label it: {label_command(project, spec, board.name)}"
        )
    if not _same_chip(board.chip, chip):
        raise EdeployError(
            f"board {board.name} is labelled {wanted}, but its chip is {board.chip} and the spec's probe.chip is "
            f"{chip}: fix the label ({label_command(project, spec, board.name).removesuffix(spec)}) or the spec"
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


def candidates(bench: Bench, project: str, spec: str, chip: str) -> list[Candidate]:
    """The boards labelled `<project>=<spec>` on present, non-manual probes, by name. Every labelled board must have
    `chip`. None is an error naming the label, the labelled boards that can't be used and why, and the command that
    labels one. Touches no hardware and takes no lock."""
    labelled = [b for b in bench.boards() if b.profiles.get(project) == spec]
    for board in labelled:
        check_board(board, project, spec, chip)
    present = _present_probes(bench)
    manual = {p.name for p in bench.probes() if p.manual}
    found = [
        Candidate(board, board.placement.port_name, bench.holder_of(board.placement.lock))
        for board in labelled
        if board.placement is not None and present.get(board.placement.probe, False)
    ]
    if found:
        return found
    text = f"no board labelled {label(project, spec)} is on a probe that's on USB"
    if labelled:
        text += f" ({'; '.join(_why_not(b, manual) for b in labelled)})"
    if bench.probe_rs_error:
        text += f". Listing probes failed: {bench.probe_rs_error}"
    raise EdeployError(f"{text}. Label a board wired as the spec says: {label_command(project, spec)}")


def named(bench: Bench, name: str, project: str, spec: str, chip: str) -> Candidate:
    """The board called `name` as a candidate: it must carry the spec's label, have its chip and be on a present
    probe."""
    try:
        board = bench.inventory.board(name)
    except NotFound as e:
        raise EdeployError(str(e)) from None
    check_board(board, project, spec, chip)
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
    bench: Bench, project: str, spec: str, chip: str, environ: Mapping[str, str] | None = None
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
            f"running under a lease of port {port} with no board recorded on it: edeploy flashes only a board "
            f"labelled {label(project, spec)}. Lease the board instead (probectl run --board NAME -- …)"
        )
    try:
        board = bench.inventory.board(name)
    except NotFound as e:
        raise EdeployError(f"the leased board: {e}") from None
    return Leased(check_board(board, project, spec, chip), selector)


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
