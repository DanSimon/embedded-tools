"""The `probectl` command (click, rich output, `--json`): edit and show the inventory, scan, and run under a lease."""

from __future__ import annotations

import functools
import json
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
import webbrowser
from collections.abc import Callable, Sequence
from typing import Any, TextIO, TypeVar

import click
from rich.console import Console, RenderableType
from rich.padding import Padding
from rich.table import Table
from rich.text import Text

from probectl.bench import Bench, BoardTarget, Lease, MatchTarget, ProbeTarget, Target, run_env
from probectl.chips import family_of
from probectl.errors import BenchError
from probectl.inventory import UNSET, Board, Probe, check_name, check_tags, parse_port
from probectl.jsonout import (
    board_json,
    lease_json,
    probe_json,
    probe_list_json,
    probe_status_json,
    scan_json,
    undeclared,
)
from probectl.locks import Busy, Holder, describe_holder, holder_info, holder_name, repo_and_worktree
from probectl.paths import db_path
from probectl.probe_rs import ListedProbe
from probectl.scan import (
    AddProbe,
    ExistingBoard,
    Found,
    Identify,
    NewBoard,
    ScanReport,
    describe_chip,
    scan,
    suggest_name,
)
from probectl.specs import SpecDir, check_spec, fitting
from probectl.support import unsupported

#: Exit status when a lease is held by someone else (EX_TEMPFAIL).
EXIT_BUSY = 75

F = TypeVar("F", bound=Callable[..., Any])

# Output


def _console(file: TextIO) -> Console:
    # Never wrap into a pipe; on a terminal, rich wraps to its width.
    return Console(file=file, highlight=False, markup=False, emoji=False, width=None if file.isatty() else 1000)


def _show(*items: RenderableType) -> None:
    console = _console(sys.stdout)
    if console.is_terminal:
        console.print(*items)
        return
    with console.capture() as captured:  # rich pads table cells: drop the trailing spaces from piped output
        console.print(*items)
    sys.stdout.write("".join(line.rstrip() + "\n" for line in captured.get().splitlines()))
    sys.stdout.flush()


def _say(*parts: str | tuple[str, str]) -> None:
    """Print one line to stdout, from plain strings and `(text, style)` pairs."""
    _show(Text.assemble(*parts))


def _err(text: str) -> None:
    _console(sys.stderr).print(Text.assemble(("probectl: ", "bold red"), text))


def _warn(text: str) -> None:
    _console(sys.stderr).print(Text.assemble(("probectl: warning: ", "yellow"), text))


def _emit_json(data: Any) -> None:
    click.echo(json.dumps(data, indent=2))


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("s" if n != 1 else "")


def _tags(tags: frozenset[str]) -> str:
    return " ".join(sorted(tags))


def _dim(text: str) -> Text:
    return Text(text, style="dim")


def _or_dash(text: str | None) -> Text:
    return Text(text) if text else _dim("-")


def _holder_short(holder: Holder | None) -> str:
    if not holder:
        return "held"
    who = f"pid {holder.get('pid', '?')}"
    name = holder_name(holder)
    if name:
        who += f" ({name})"
    return f"held by {who}"


def _grid() -> Table:
    """A borderless, headerless table, for rows under a heading."""
    return Table(box=None, show_header=False, padding=(0, 1), pad_edge=False)


def _indented(table: Table, indent: int = 2) -> Padding:
    return Padding(table, (0, 0, 0, indent), expand=False)


def _presence(bench: Bench, probe: Probe) -> tuple[str, str]:
    if bench.probe_rs_error:
        return "unknown", "yellow"
    return ("present", "green") if bench.is_present(probe) else ("absent", "red")


# Argument helpers


def _int(text: str) -> int:
    try:
        return int(text, 0)
    except ValueError:
        raise click.BadParameter(f"{text!r} isn't a number") from None


def _int_or_clear(text: str | None) -> Any:
    """A `board set` number option: unset when not given, `None` (clear) when empty, else the number."""
    if text is None:
        return UNSET
    return _int(text) if text else None


def _holder(purpose: str) -> Holder:
    repo, worktree = repo_and_worktree()
    return holder_info(purpose=purpose, repo=repo, worktree=worktree)


def _check_spec(spec: str, chip: str, spec_dir: str | None) -> None:
    """Refuse `spec` for a `chip` board if it names another chip, and warn if it can't be checked."""
    warning = check_spec(spec, chip, SpecDir.find(spec_dir))
    if warning:
        _warn(f"{warning}; stored it anyway")


json_option = click.option("--json", "as_json", is_flag=True, help="Print JSON instead of text.")
tag_option = click.option("--tag", "tags", multiple=True, metavar="TAG", help="Add this tag. Repeatable.")
untag_option = click.option(
    "--untag", "untags", multiple=True, metavar="TAG", help="Remove this tag, if it has it. Repeatable."
)
spec_dir_option = click.option(
    "--spec-dir", type=click.Path(file_okay=False), help="Where specs are (default: $BOARDSPEC_DIR)."
)


def with_bench(*, read_only: bool = False) -> Callable[[F], F]:
    """Open the inventory for a command, passing the `Bench` as its first argument. Read-only ones create nothing."""

    def decorate(fn: F) -> F:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            bench = Bench.open(create=not read_only)
            try:
                return fn(bench, *args, **kwargs)
            finally:
                bench.close()

        return wrapper  # type: ignore[return-value]

    return decorate


# The command group


@click.group(context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 100})
def cli() -> None:
    """Bench inventory and probe leases."""


# Probes


@cli.group()
def probe() -> None:
    """List, show, add, change or remove probes."""


@probe.command("list")
@click.option("--all", "show_all", is_flag=True, help="Also list unplaced boards.")
@json_option
@with_bench(read_only=True)
def probe_list(bench: Bench, show_all: bool, as_json: bool) -> int:
    """Show probes, their ports and boards, and who holds each port.

    Touches no target. Probes on USB that aren't in the inventory are listed too.
    """
    held = dict(bench.status())
    if as_json:
        _emit_json(probe_list_json(bench, held))
        if bench.probe_rs_error:
            _err(f"can't tell which probes are on USB: {bench.probe_rs_error}")
        return 0
    boards = bench.boards()
    probes = bench.probes()
    bench.listed()
    unknown = undeclared(bench)
    unplaced = [b for b in boards if b.placement is None]
    if not probes and not boards:
        _say(f"The inventory ({bench.inventory.path}) is empty.")
    for p in probes:
        _probe_heading(bench, p)
        _show(_indented(_ports_table(bench, p, held, header=False)))
    if bench.probe_rs_error:
        _err(f"can't tell which probes are on USB: {bench.probe_rs_error}")
    if unknown:
        _say(("Probes on USB that aren't in the inventory:", "bold"))
        table = _grid()
        for base, entries in unknown.items():
            table.add_row(base, f"{entries[0].name}, {_plural(len(entries), 'interface')}")
        _show(_indented(table))
    if show_all:
        _say(("Unplaced boards:", "bold") if unplaced else "No unplaced boards.")
        if unplaced:
            table = _grid()
            for b in unplaced:
                table.add_row(Text(b.name, style="bold"), b.chip, _or_dash(b.spec), _tags(b.tags), _dim(b.description))
            _show(_indented(table))
    elif unplaced:
        _say(f"{_plural(len(unplaced), 'unplaced board')} (--all lists them, as does `probectl board list`).")
    return 0


def _probe_heading(bench: Bench, p: Probe) -> None:
    presence, style = _presence(bench, p)
    parts: list[str | tuple[str, str]] = [
        (p.name, "bold"),
        f"  {p.selector}  {_plural(p.ports, 'port')}, ",
        (presence, style),
    ]
    if p.manual:
        parts.append(", manual")
    if p.tags:
        parts.append(f"  tags {_tags(p.tags)}")
    if p.description:
        parts.append((f"  # {p.description}", "dim"))
    _say(*parts)


def _ports_table(bench: Bench, p: Probe, held: dict[str, Holder | None], *, header: bool) -> Table:
    table = _grid()
    if header:
        table = Table(box=None, padding=(0, 1), pad_edge=False, header_style="bold")
        for column in ("Port", "Board", "Chip", "Spec", "Tags", "Lease"):
            table.add_column(column)
    for n in range(p.ports):
        board = bench.inventory.board_at(p.name, n)
        lock = f"port/{p.port_name(n)}"
        state = Text(_holder_short(held[lock]), style="yellow") if lock in held else Text("")
        if board is None:
            table.add_row(p.port_name(n), _dim("-"), "", "", "", state)
        else:
            table.add_row(
                p.port_name(n),
                Text(board.name, style="bold"),
                board.chip,
                _or_dash(board.spec),
                _tags(board.tags),
                state,
            )
    return table


@probe.command("show")
@click.argument("name")
@json_option
@with_bench(read_only=True)
def probe_show(bench: Bench, name: str, as_json: bool) -> int:
    """Show a probe: its fields, whether it's on USB, and its ports."""
    p = bench.inventory.probe(name)
    held = dict(bench.status())
    bench.listed()
    if as_json:
        data = probe_status_json(bench, p, held)
        data["interfaces"] = [str(e.selector) for e in bench.interfaces(p)]
        _emit_json(data)
        return 0
    presence, style = _presence(bench, p)
    if bench.probe_rs_error:
        presence += f" ({bench.probe_rs_error})"
    interfaces = ", ".join(str(e.selector) for e in bench.interfaces(p))
    _say((p.name, "bold"))
    fields = _grid()
    fields.add_row("Selector", p.selector)
    fields.add_row("Ports", str(p.ports))
    fields.add_row("On USB", Text(presence, style=style))
    if interfaces:
        fields.add_row("Interfaces", interfaces)
    fields.add_row("Manual", "yes (only used when named)" if p.manual else "no")
    fields.add_row("Tags", _or_dash(_tags(p.tags)))
    fields.add_row("Description", _or_dash(p.description))
    _show(_indented(fields))
    _show(_indented(_ports_table(bench, p, held, header=True)))
    return 0


@probe.command("add")
@click.argument("name")
@click.option("--selector", required=True, help="VID:PID:SERIAL, from `probe-rs list` without any -N.")
@click.option("--ports", type=int, default=1, show_default=True, help="How many ports (targets) it has.")
@click.option("--manual", is_flag=True, help="Only use it when named, never by tag.")
@click.option("--description", default="")
@tag_option
@json_option
@with_bench()
def probe_add(
    bench: Bench,
    name: str,
    selector: str,
    ports: int,
    manual: bool,
    description: str,
    tags: tuple[str, ...],
    as_json: bool,
) -> int:
    """Add a probe."""
    p = bench.inventory.add_probe(name, selector, ports=ports, manual=manual, description=description, tags=tags)
    if as_json:
        _emit_json(probe_json(p))
    else:
        _say(f"Added probe {p.name} ({p.selector}, {_plural(p.ports, 'port')}).")
    return 0


@probe.command("set")
@click.argument("name")
@click.option("--selector")
@click.option("--ports", type=int)
@click.option("--manual/--no-manual", default=None)
@click.option("--description")
@tag_option
@untag_option
@json_option
@with_bench()
def probe_set(
    bench: Bench,
    name: str,
    selector: str | None,
    ports: int | None,
    manual: bool | None,
    description: str | None,
    tags: tuple[str, ...],
    untags: tuple[str, ...],
    as_json: bool,
) -> int:
    """Change a probe."""
    p = bench.inventory.set_probe(
        name,
        selector=selector if selector is not None else UNSET,
        ports=ports if ports is not None else UNSET,
        manual=manual if manual is not None else UNSET,
        description=description if description is not None else UNSET,
        add_tags=tags,
        remove_tags=untags,
    )
    if as_json:
        _emit_json(probe_json(p))
    else:
        _say(f"Updated probe {name}.")
    return 0


@probe.command("rm")
@click.argument("name")
@json_option
@with_bench()
def probe_rm(bench: Bench, name: str, as_json: bool) -> int:
    """Remove a probe (its boards become unplaced)."""
    bench.remove_probe(name, holder=_holder("probectl probe rm"))
    if as_json:
        _emit_json({"removed": name})
    else:
        _say(f"Removed probe {name}.")
    return 0


# Boards


@cli.group()
def board() -> None:
    """List, show, add, change, rename or remove boards."""


@board.command("list")
@json_option
@with_bench(read_only=True)
def board_list(bench: Bench, as_json: bool) -> int:
    """Show every board, placed or not (touches no hardware)."""
    boards = bench.boards()
    if as_json:
        _emit_json([board_json(b) for b in boards])
        return 0
    if not boards:
        _say(f"No boards in the inventory ({bench.inventory.path}).")
        return 0
    table = Table(box=None, padding=(0, 1), pad_edge=False, header_style="bold")
    for column in ("Board", "Chip", "Port", "Spec", "Tags", "Description"):
        table.add_column(column)
    for b in boards:
        port = b.placement.port_name if b.placement else None
        table.add_row(
            Text(b.name, style="bold"), b.chip, _or_dash(port), _or_dash(b.spec), _tags(b.tags), _dim(b.description)
        )
    _show(table)
    return 0


@board.command("show")
@click.argument("name")
@json_option
@with_bench(read_only=True)
def board_show(bench: Bench, name: str, as_json: bool) -> int:
    """Show a board: its fields, placement and lease."""
    b = bench.inventory.board(name)
    held = dict(bench.status())
    placement = b.placement
    probe = bench.inventory.probe(placement.probe) if placement else None
    if probe is not None:
        bench.listed()
    if as_json:
        data = board_json(b)
        if placement is not None and probe is not None:
            data["placement"].update(lease_json(held, placement.lock))
            data["placement"]["present"] = None if bench.probe_rs_error else bench.is_present(probe)
        _emit_json(data)
        return 0
    _say((b.name, "bold"))
    fields = _grid()
    fields.add_row("Chip", b.chip)
    fields.add_row("Device ID", _or_dash(b.device_id))
    fields.add_row("DPIDR", _or_dash(f"0x{b.dpidr:08X}" if b.dpidr is not None else None))
    fields.add_row("Device code", _or_dash(_device_code(b)))
    fields.add_row("Flash", _or_dash(f"{b.flash_kb} KB" if b.flash_kb is not None else None))
    fields.add_row("Spec", _or_dash(b.spec))
    fields.add_row("Tags", _or_dash(_tags(b.tags)))
    fields.add_row("Description", _or_dash(b.description))
    if placement is None or probe is None:
        fields.add_row("Port", _dim("unplaced"))
    else:
        presence, style = _presence(bench, probe)
        fields.add_row("Port", Text.assemble(placement.port_name, " (probe ", (presence, style), ")"))
        fields.add_row("Placed", placement.placed_at)
        fields.add_row("Verified", _or_dash(placement.verified_at))
        if placement.lock in held:
            fields.add_row("Lease", Text(f"held by {describe_holder(held[placement.lock])}", style="yellow"))
        else:
            fields.add_row("Lease", "free")
    _show(_indented(fields))
    return 0


def _device_code(board: Board) -> str | None:
    """The board's device code in hex, with the line it names if its family knows it: `0x466 (STM32G03x/G04x)`."""
    if board.device_code is None:
        return None
    text = f"0x{board.device_code:03X}"
    family = family_of(board.chip)
    line = family.lines.get(board.device_code) if family else None
    return f"{text} ({line.name})" if line else text


@board.command("add")
@click.argument("name")
@click.option("--chip", required=True, help="probe-rs chip name (`probe-rs chip list`).")
@click.option("--dpidr", help="The DPIDR (0x... for hex).")
@click.option("--device-code", help="The vendor's device code (0x... for hex; scan reads it).")
@click.option("--flash-kb", type=int, help="The flash size in KB (scan reads it).")
@click.option("--device-id", help="The chip's unique device ID, in hex (scan reads it).")
@click.option("--at", "at", metavar="PORT", help="Place it on this port (PROBE.N).")
@click.option("--description", default="")
@click.option("--spec", help="Its spec's name: what kind of board it is.")
@spec_dir_option
@tag_option
@json_option
@with_bench()
def board_add(
    bench: Bench,
    name: str,
    chip: str,
    dpidr: str | None,
    device_code: str | None,
    flash_kb: int | None,
    device_id: str | None,
    at: str | None,
    description: str,
    spec: str | None,
    spec_dir: str | None,
    tags: tuple[str, ...],
    as_json: bool,
) -> int:
    """Add a board, and place it if --at is given.

    A spec that names another chip is refused.
    """
    if spec:
        _check_spec(spec, chip, spec_dir)
    b = bench.add_board(
        name,
        chip,
        at=bench.inventory.port(at) if at else None,
        holder=_holder("probectl board add"),
        dpidr=_int(dpidr) if dpidr else None,
        device_code=_int(device_code) if device_code else None,
        flash_kb=flash_kb,
        device_id=device_id,
        description=description,
        spec=spec or None,
        tags=tags,
    )
    if as_json:
        _emit_json(board_json(b))
    else:
        where = f" on {b.placement.port_name}" if b.placement else ""
        _say(f"Added board {b.name}{where}.")
    return 0


@board.command("set")
@click.argument("name")
@click.option("--chip")
@click.option("--dpidr", help="DPIDR; empty clears it.")
@click.option("--device-code", help="Device code; empty clears it.")
@click.option("--flash-kb", help="Flash size in KB; empty clears it.")
@click.option("--device-id", help="Device ID in hex; empty clears it.")
@click.option("--description")
@click.option("--spec", help="Its spec's name; empty clears it.")
@spec_dir_option
@tag_option
@untag_option
@json_option
@with_bench()
def board_set(
    bench: Bench,
    name: str,
    chip: str | None,
    dpidr: str | None,
    device_code: str | None,
    flash_kb: str | None,
    device_id: str | None,
    description: str | None,
    spec: str | None,
    spec_dir: str | None,
    tags: tuple[str, ...],
    untags: tuple[str, ...],
    as_json: bool,
) -> int:
    """Change a board (not its name or placement).

    A spec that names another chip than the board's is refused.
    """
    current = bench.inventory.board(name)
    new_spec = current.spec if spec is None else spec
    if new_spec and (spec or chip):
        _check_spec(new_spec, chip or current.chip, spec_dir)
    b = bench.inventory.set_board(
        name,
        chip=chip if chip is not None else UNSET,
        dpidr=_int_or_clear(dpidr),
        device_code=_int_or_clear(device_code),
        flash_kb=_int_or_clear(flash_kb),
        device_id=(device_id or None) if device_id is not None else UNSET,
        description=description if description is not None else UNSET,
        spec=(spec or None) if spec is not None else UNSET,
        add_tags=tags,
        remove_tags=untags,
    )
    if as_json:
        _emit_json(board_json(b))
    else:
        _say(f"Updated board {name}.")
    return 0


@board.command("rename")
@click.argument("name")
@click.argument("new")
@json_option
@with_bench()
def board_rename(bench: Bench, name: str, new: str, as_json: bool) -> int:
    """Rename a board, keeping its fields, tags and placement."""
    b = bench.rename_board(name, new, holder=_holder("probectl board rename"))
    if as_json:
        _emit_json(board_json(b))
    else:
        _say(f"Renamed board {name} to {new}.")
    return 0


@board.command("rm")
@click.argument("name")
@json_option
@with_bench()
def board_rm(bench: Bench, name: str, as_json: bool) -> int:
    """Remove a board."""
    bench.remove_board(name, holder=_holder("probectl board rm"))
    if as_json:
        _emit_json({"removed": name})
    else:
        _say(f"Removed board {name}.")
    return 0


# Placement


@cli.command()
@click.argument("board_name", metavar="BOARD")
@click.argument("port", metavar="PORT")
@json_option
@with_bench()
def place(bench: Bench, board_name: str, port: str, as_json: bool) -> int:
    """Record that BOARD is on PORT (PROBE.N).

    Unplaces whatever was there.
    """
    probe_name, n = bench.inventory.port(port)
    displaced = bench.place(board_name, probe_name, n, holder=_holder("probectl place"))
    if as_json:
        _emit_json(
            {
                "board": board_json(bench.inventory.board(board_name)),
                "displaced": displaced.name if displaced else None,
            }
        )
    else:
        extra = f" ({displaced.name} unplaced)" if displaced else ""
        _say(f"Placed {board_name} on {probe_name}.{n}{extra}.")
    return 0


@cli.command()
@click.argument("board_name", metavar="BOARD")
@json_option
@with_bench()
def unplace(bench: Bench, board_name: str, as_json: bool) -> int:
    """Record that BOARD is off its port."""
    bench.unplace(board_name, holder=_holder("probectl unplace"))
    if as_json:
        _emit_json(board_json(bench.inventory.board(board_name)))
    else:
        _say(f"Unplaced {board_name}.")
    return 0


# Scan


class _Skip(Exception):
    """End of input during a prompt: skip what was being asked."""


def _ask(prompt: str, default: str = "") -> str:
    shown = f"{prompt} [{default}]: " if default else f"{prompt}: "
    try:
        answer = input(shown).strip()
    except EOFError:
        raise _Skip() from None
    return answer or default


def _ask_chip(found: Found) -> str:
    """Ask for a new board's chip: a numbered candidate, or any probe-rs name."""
    if not found.candidates:
        return _ask("  Chip (probe-rs name)", found.chip or "")
    for i, name in enumerate(found.candidates, 1):
        _say(f"    {i}) {name}")
    default = found.chip if found.chip and found.chip not in found.candidates else "1"
    pick = _ask("  Chip (number or probe-rs name)", default)
    if pick.isdigit() and 1 <= int(pick) <= len(found.candidates):
        return found.candidates[int(pick) - 1]
    return pick


#: The answer to the spec question that means "no spec", when there's a default.
NO_SPEC = "-"


def _ask_spec(chip: str, where: SpecDir) -> str | None:
    """Ask for a new `chip` board's spec, offering the specs in `where` that fit the chip. None means no spec."""
    assert where.path is not None
    try:
        found = fitting(where.path, chip)
    except BenchError as e:
        _say(f"  Can't offer specs: {e}")
        found = None
    if found is not None and found.skipped:
        _say(f"  Skipped specs that don't load: {'; '.join(e.brief() for e in found.skipped)}")
    offered = found.specs if found is not None else ()
    if offered:
        table = _grid()
        for i, spec in enumerate(offered, 1):
            table.add_row(f"{i})", Text(spec.name, style="bold"), _dim(spec.get("board.description") or ""))
        _show(_indented(table, 4))
    elif found is not None:
        _say(f"  No spec in {where.path} is for a {chip}.")
    default = "1" if len(offered) == 1 else ""
    none = f"{NO_SPEC} for none" if default else "empty for none"
    prompt = f"  Spec (number, name, or {none})" if offered else f"  Spec (name, or {none})"
    while True:
        pick = _ask(prompt, default)
        if not pick or pick == NO_SPEC:
            return None
        if pick.isdigit() and 1 <= int(pick) <= len(offered):
            return offered[int(pick) - 1].name
        if pick in {spec.name for spec in offered}:
            return pick
        try:
            warning = check_spec(pick, chip, where)
        except BenchError as e:
            _say(f"  {e}")
            continue
        if warning:
            _say(f"  Warning: {warning}")
        return pick


def _ask_tags() -> frozenset[str]:
    while True:
        try:
            return check_tags(_ask("  Tags (space-separated, empty for none)").split())
        except BenchError as e:
            _say(f"  {e}")


def _identify_prompt(bench: Bench, where: SpecDir, unoffered: list[str]) -> Identify:
    """The scan prompt for an unknown board. A new board asked no spec question (no specs directory) is added to
    `unoffered`."""

    def identify(found: Found, candidates: list[Board]) -> NewBoard | ExistingBoard | None:
        _say((found.port_name, "bold"), f": unknown board ({', '.join(describe_chip(found))})")
        if found.recorded is not None:
            _say(f"  The inventory has {found.recorded.name} ({found.recorded.chip}) here.")
        try:
            while True:
                choice = _ask("  [n]ew board, [e]xisting board, or [s]kip", "n" if not candidates else "e").lower()
                if choice.startswith("s"):
                    return None
                if choice.startswith("e"):
                    if not candidates:
                        _say("  No boards without a device ID to choose from.")
                        continue
                    table = _grid()
                    for i, b in enumerate(candidates, 1):
                        port = b.placement.port_name if b.placement else "unplaced"
                        table.add_row(
                            f"{i})", Text(b.name, style="bold"), b.chip, port, _or_dash(b.spec), _tags(b.tags)
                        )
                    _show(_indented(table, 4))
                    pick = _ask("  Which board (number or name)", "1")
                    if pick.isdigit() and 1 <= int(pick) <= len(candidates):
                        return ExistingBoard(candidates[int(pick) - 1].name)
                    if pick in {b.name for b in candidates}:
                        return ExistingBoard(pick)
                    _say(f"  No such board: {pick}")
                    continue
                if choice.startswith("n"):
                    chip = _ask_chip(found)
                    if not chip:
                        _say("  A board needs a chip.")
                        continue
                    name = _ask_name("board", suggest_name(chip, (b.name for b in bench.boards())), bench)
                    description = _ask("  Description")
                    spec = _ask_spec(chip, where) if where.path is not None else None
                    if where.path is None:
                        unoffered.append(name)
                    return NewBoard(name, chip, description, spec, _ask_tags())
        except _Skip:
            return None

    return identify


def _ask_name(kind: str, default: str, bench: Bench, prompt: str = "  Name") -> str:
    """Ask for a new board's or probe's name until it's a valid one no other board or probe has. Empty only if
    there's no default (to skip)."""
    taken = {b.name for b in bench.boards()} if kind == "board" else {p.name for p in bench.probes()}
    while True:
        name = _ask(prompt, default)
        if not name:
            return name
        try:
            check_name(kind, name)
        except BenchError as e:
            _say(f"  {e}")
            continue
        if name in taken:
            _say(f"  There's already a {kind} {name}.")
            continue
        return name


def _add_probe_prompt(bench: Bench) -> AddProbe:
    def add_probe(base: str, entries: list[ListedProbe]) -> tuple[str, bool] | None:
        n = _plural(len(entries), "interface")
        _say((base, "bold"), f": probe on USB that isn't in the inventory ({entries[0].name}, {n})")
        try:
            name = _ask_name("probe", "", bench, "  Name to add it as (empty skips)")
            if not name:
                return None
            manual = _ask("  Only use it when named (manual)? [y/N]").lower().startswith("y")
        except _Skip:
            return None
        return name, manual

    return add_probe


#: How each scan outcome is styled.
OUTCOME_STYLES = {
    "verified": "green",
    "moved": "cyan",
    "identified": "cyan",
    "cleared": "cyan",
    "unverified": "yellow",
    "no-answer": "yellow",
    "held": "yellow",
    "skipped": "yellow",
    "identify": "bold red",
    "locked": "bold red",
    "blocked": "bold red",
    "unreachable": "red",
    "error": "bold red",
}


@cli.command("scan")
@click.argument("ports", nargs=-1, metavar="[PORT|PROBE]...")
@click.option(
    "-i",
    "--interactive/--no-input",
    "interactive",
    default=None,
    help="Ask about unknown boards and probes (default: when stdin is a terminal), or never ask.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Report what would change, and change nothing in the inventory (RP2040 boards are still rebooted).",
)
@click.option("--clear-empty", is_flag=True, help="Unplace boards recorded on ports where nothing answers.")
@click.option("--json", "as_json", is_flag=True, help="Print JSON instead of text (never asks).")
@spec_dir_option
@with_bench()
def scan_cmd(
    bench: Bench,
    ports: tuple[str, ...],
    interactive: bool | None,
    dry_run: bool,
    clear_empty: bool,
    as_json: bool,
    spec_dir: str | None,
) -> int:
    """Attach on each free port and bring the inventory up to date.

    Scans every port of every declared probe that's on USB, or just the given ones. A new board's spec is asked
    for from the specs that fit its chip. Reading an RP2040 board's ID reboots it, so its firmware restarts.
    """
    if as_json and interactive:
        raise click.UsageError("--json can't ask questions: drop -i")
    if interactive is None:
        interactive = sys.stdin.isatty() and not as_json
    if dry_run:
        interactive = False
    where = SpecDir.find(spec_dir)
    unoffered: list[str] = []
    report = scan(
        bench,
        ports,
        identify=_identify_prompt(bench, where, unoffered) if interactive else None,
        add_probe=_add_probe_prompt(bench) if interactive else None,
        dry_run=dry_run,
        clear_empty=clear_empty,
        holder=_holder("probectl scan"),
    )
    if unoffered:
        report.warnings.append(f"specs weren't offered for {', '.join(unoffered)}: {where.why}")
    code = _scan_status(report, dry_run)
    if as_json:
        _emit_json(scan_json(report, dry_run))
        if report.probe_rs_error:
            _err(f"can't scan: {report.probe_rs_error}")
    else:
        _print_scan(report, dry_run)
    return code


def _scan_status(report: ScanReport, dry_run: bool) -> int:
    if report.probe_rs_error or report.needs_attention or report.errors:
        return 1
    return 1 if dry_run and _scan_changes(report) else 0


def _scan_changes(report: ScanReport) -> bool:
    return bool(report.resized) or any(r.changes for r in report.ports)


def _print_scan(report: ScanReport, dry_run: bool) -> None:
    if report.probe_rs_error:
        _err(f"can't scan: {report.probe_rs_error}")
        return
    for name in report.added:
        _say(f"Added probe {name}.")
    for name, was, count in report.resized:
        _say(f"Probe {name}: " + (f"would have {count} ports" if dry_run else f"{count} ports") + f" (was {was}).")
    if report.ports:
        table = _grid()
        for r in report.ports:
            table.add_row(r.port, Text(r.outcome, style=OUTCOME_STYLES.get(r.outcome, "")), r.message)
        _show(table)
    for p in report.absent:
        _say((p.name, "bold"), ": ", ("not on USB", "red"), f" ({p.selector})")
    for base, entries in report.unknown.items():
        _say((base, "bold"), f": on USB but not in the inventory ({entries[0].name}); add it with `probectl probe add`")
    for warning in report.warnings:
        _say(("warning", "yellow"), f": {warning}")
    if report.errors:
        _say((f"{len(report.errors)} port(s) couldn't be read", "bold red"), ": the boards recorded there stay.")
    attention = report.needs_attention
    locked = [r for r in attention if r.outcome == "locked"]
    unidentified = len(attention) - len(locked)
    if unidentified:
        _say(
            (f"{unidentified} port(s) need attention", "bold red"),
            ": run `probectl scan -i`, or `probectl place` for boards without a readable ID.",
        )
    if locked:
        _say(
            (f"{len(locked)} port(s) have a locked chip", "bold red"),
            ": erase-all to unlock it and scan again, or add it with `probectl board add` and `probectl place`.",
        )
    if attention or not dry_run:
        return
    _say("Nothing changed (dry run)." if _scan_changes(report) else "Nothing to do.")


# Leases


@cli.command()
@json_option
@with_bench(read_only=True)
def status(bench: Bench, as_json: bool) -> int:
    """Show every held lease and its holder."""
    held = bench.status()
    if as_json:
        _emit_json([{"lock": name, "holder": holder} for name, holder in held])
        return 0
    if not held:
        _say("No leases held.")
        return 0
    table = Table(box=None, padding=(0, 1), pad_edge=False, header_style="bold")
    table.add_column("Lease")
    table.add_column("Holder")
    for name, holder in held:
        table.add_row(Text(name, style="bold"), describe_holder(holder))
    _show(table)
    return 0


def target_options(fn: F) -> F:
    """The TARGET options: --spec and --tag, which combine, or --board, or --probe."""
    for decorator in reversed(
        (
            click.option("--spec", help="Any free board with this spec."),
            click.option(
                "--tag", "tags", multiple=True, metavar="TAG", help="Any free board with this tag. Repeatable."
            ),
            click.option("--board", "board_name", help="This board, wherever it's placed."),
            click.option("--probe", "probe_port", metavar="PROBE[.PORT]", help="One port of this probe, or all of it."),
        )
    ):
        fn = decorator(fn)
    return fn


def _target(spec: str | None, tags: tuple[str, ...], board_name: str | None, probe_port: str | None) -> Target:
    match = spec is not None or bool(tags)
    if sum((match, board_name is not None, probe_port is not None)) != 1:
        raise click.UsageError("give --spec and --tag (either or both), or --board, or --probe")
    if board_name:
        return BoardTarget(board_name)
    if probe_port:
        name, port = parse_port(probe_port)
        return ProbeTarget(name, port)
    return MatchTarget(spec or None, check_tags(tags))


def _lease(bench: Bench, target: Target, wait: bool, purpose: str) -> Lease:
    def on_wait(what: str, holders: list[tuple[str, Holder | None]]) -> None:
        who = "; ".join(f"{name}: {describe_holder(h)}" for name, h in holders)
        _err(f"waiting for {what} ({who})")

    try:
        return bench.lease([target], _holder(purpose), wait=wait, on_wait=on_wait)
    except Busy as e:
        _err(f"{e}. Pass --wait to wait")
        raise click.exceptions.Exit(EXIT_BUSY) from None


def _run_child(command: list[str], env: dict[str, str]) -> int:
    try:
        proc = subprocess.Popen(command, env=env)
    except OSError as e:
        _err(f"can't run {command[0]}: {e}")
        return 127
    while True:
        try:
            code = proc.wait()
            break
        except KeyboardInterrupt:
            continue  # the child got the same SIGINT; wait for it to finish before releasing
    return 128 - code if code < 0 else code


@cli.command(context_settings={"allow_interspersed_args": False, "ignore_unknown_options": True})
@target_options
@click.option("--wait", is_flag=True, help="Wait for a held target, instead of failing.")
@click.argument("command", nargs=-1, type=click.UNPROCESSED, metavar="-- COMMAND...")
@with_bench()
def run(
    bench: Bench,
    spec: str | None,
    tags: tuple[str, ...],
    board_name: str | None,
    probe_port: str | None,
    wait: bool,
    command: tuple[str, ...],
) -> int:
    """Run a command holding a lease on a target.

    The command gets PROBE_RS_PROBE (and PROBECTL_*) set; the lease is released when it exits, and probectl exits
    with its status.
    """
    target = _target(spec, tags, board_name, probe_port)
    argv = list(command)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        raise click.UsageError("nothing to run: give a command after --")
    purpose = "probectl run: " + shlex.join(argv)
    with _lease(bench, target, wait, purpose[:200]) as lease:
        return _run_child(argv, run_env(lease.pick(target)))


@cli.command()
@target_options
@click.option("--wait", is_flag=True, help="Wait for a held target, instead of failing.")
@with_bench()
def shell(
    bench: Bench,
    spec: str | None,
    tags: tuple[str, ...],
    board_name: str | None,
    probe_port: str | None,
    wait: bool,
) -> int:
    """Lease a target and start $SHELL holding it."""
    target = _target(spec, tags, board_name, probe_port)
    with _lease(bench, target, wait, "probectl shell") as lease:
        pick = lease.pick(target)
        if pick.board:
            what = pick.board.name
        else:
            what = pick.probe.port_name(pick.port) if pick.port is not None else pick.probe.name
        _err(f"holding {what} until this shell exits")
        return _run_child([os.environ.get("SHELL") or "/bin/sh"], run_env(pick))


@cli.command()
@target_options
@json_option
@with_bench(read_only=True)
def which(
    bench: Bench,
    spec: str | None,
    tags: tuple[str, ...],
    board_name: str | None,
    probe_port: str | None,
    as_json: bool,
) -> int:
    """Print a target's selector, without a lease.

    Racy: for lookups only.
    """
    target = _target(spec, tags, board_name, probe_port)
    found: Board | None = None
    if isinstance(target, MatchTarget):
        probes = {p.name: p for p in bench.probes()}
        present = [
            b
            for b in bench.find_boards(target.spec, target.tags)
            if b.placement and bench.is_present(probes[b.placement.probe])
        ]
        if not present:
            if bench.probe_rs_error:
                raise BenchError(f"can't find any {target}: {bench.probe_rs_error}")
            raise BenchError(f"no {target} on a probe that's on USB")
        found = present[0]
    elif isinstance(target, BoardTarget):
        found = bench.inventory.board(target.name)
        if found.placement is None:
            raise BenchError(f"board {found.name} isn't placed on a probe")
    if found is not None:
        assert found.placement is not None
        p = bench.inventory.probe(found.placement.probe)
        port: int | None = found.placement.port
        selector = bench.port_selector(p, found.placement.port)
    else:
        assert isinstance(target, ProbeTarget)
        p = bench.inventory.probe(target.name)
        port = target.port
        selector = p.selector if port is None else bench.port_selector(p, port)
    if as_json:
        _emit_json(
            {
                "selector": selector,
                "probe": p.name,
                "port": p.port_name(port) if port is not None else None,
                "board": found.name if found else None,
            }
        )
    else:
        click.echo(selector)
    return 0


# Web UI


@cli.command()
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help="Address to listen on. There's no authentication: anything that reaches it can use the page.",
)
@click.option("--port", type=int, default=7878, show_default=True, help="Port to listen on (0 picks a free one).")
@click.option(
    "--allowed-host",
    "allowed_hosts",
    multiple=True,
    metavar="NAME",
    help="Also answer API requests for this hostname, as a reverse proxy forwards them. Repeatable.",
)
@spec_dir_option
@click.option("--open", "open_browser", is_flag=True, help="Open the page in the default browser.")
def serve(host: str, port: int, allowed_hosts: tuple[str, ...], spec_dir: str | None, open_browser: bool) -> int:
    """Serve a web page and JSON API over the bench: probes, boards, leases and scans.

    Runs until Ctrl-C or SIGTERM. A scan in progress stops with it.
    """
    from probectl.web import App, make_server
    from probectl.web.server import is_loopback

    server = make_server(App(spec_dir=spec_dir, allowed_hosts=allowed_hosts), host, port)
    if not is_loopback(host):
        _warn(f"listening on {host} without authentication: anything that reaches it can scan and add boards")
    _say(f"Serving the bench at {server.url} (Ctrl-C stops)")

    def stop(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, stop)
    if open_browser:
        webbrowser.open(server.url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, previous)
        server.server_close()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run `probectl`, returning its exit status."""
    reason = unsupported("probectl")
    if reason is not None:
        print(reason, file=sys.stderr)
        return 1
    try:
        code = cli.main(args=list(argv) if argv is not None else None, prog_name="probectl", standalone_mode=False)
    except click.ClickException as e:
        e.show()
        return e.exit_code
    except click.exceptions.Exit as e:
        return e.exit_code
    except click.Abort:
        _err("aborted")
        return 1
    except Busy as e:
        _err(str(e))
        return EXIT_BUSY
    except BenchError as e:
        _err(str(e))
        return 1
    except sqlite3.Error as e:
        _err(f"inventory {db_path()}: {e}")
        return 1
    except OSError as e:
        _err(f"{e.filename}: {e.strerror}" if e.filename else str(e))
        return 1
    return code if isinstance(code, int) else 0


if __name__ == "__main__":
    sys.exit(main())
