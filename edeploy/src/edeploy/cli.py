"""The `edeploy` command (click, rich): a thin layer over the library that parses options and prints."""

from __future__ import annotations

import contextlib
import functools
import os
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, TextIO, TypeVar

import click
from rich.console import Console
from rich.text import Text

import boardspec
from edeploy import boards, probe_rs
from edeploy.cargo import build as cargo_build
from edeploy.errors import Busy, EdeployError
from edeploy.plan import BuildPlan
from edeploy.project import Project
from probectl import Bench, BenchError, Holder, describe_holder, holder_info, repo_and_worktree
from probectl.support import unsupported

F = TypeVar("F", bound=Callable[..., Any])


def _console(file: TextIO) -> Console:
    # Never wrap into a pipe; on a terminal, rich wraps to its width.
    return Console(file=file, highlight=False, markup=False, emoji=False, width=None if file.isatty() else 1000)


def _err(text: str) -> None:
    _console(sys.stderr).print(Text.assemble(("edeploy: ", "bold red"), text))


def _say(*parts: str | tuple[str, str]) -> None:
    _console(sys.stderr).print(Text.assemble(*parts))


def _build_options(f: F) -> F:
    """The arguments `build`, `deploy` and `monitor` share: which build or spec, and what cargo builds."""
    options = [
        click.argument("build_name", metavar="[NAME]", required=False),
        click.option(
            "--spec",
            "spec",
            metavar="NAME",
            help=f"The board spec to build for [default: the build's spec, else ${boardspec.BOARD_VAR}]",
        ),
        click.option(
            "--spec-dir",
            type=click.Path(file_okay=False, path_type=Path),
            help=f"The specs directory [default: the project's specs setting, else ${boardspec.DIR_VAR}]",
        ),
        click.option("-p", "--package", metavar="NAME", help="The cargo package to build"),
        click.option("--bin", "bin_", metavar="NAME", help="The bin to build, when the package has several"),
        click.option(
            "--features",
            metavar="LIST",
            multiple=True,
            help="Cargo features to turn on as well as the spec's rust.features and the build's features",
        ),
        click.option("--profile", metavar="NAME", help="The cargo profile [default: the build's, else release]"),
    ]
    return functools.reduce(lambda g, option: option(g), reversed(options), f)


def _plan(
    build_name: str | None,
    spec: str | None,
    spec_dir: Path | None,
    package: str | None,
    bin_: str | None,
    features: tuple[str, ...],
    profile: str | None,
    tags: tuple[str, ...] = (),
) -> BuildPlan:
    if build_name is None and not spec and not os.environ.get(boardspec.BOARD_VAR):
        raise click.UsageError(f"name a build (NAME) or a board spec (--spec), or set {boardspec.BOARD_VAR}")
    return Project.find().plan(
        build_name,
        spec=spec,
        spec_dir=spec_dir,
        features=features,
        tags=tags,
        profile=profile,
        package=package,
        bin=bin_,
    )


@click.group(context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 100})
def cli() -> None:
    """Build firmware for a board spec, flash it to a bench board, and show its logs."""


@cli.command()
@_build_options
def build(
    build_name: str | None,
    spec: str | None,
    spec_dir: Path | None,
    package: str | None,
    bin_: str | None,
    features: tuple[str, ...],
    profile: str | None,
) -> None:
    """Build the project's build NAME, or for a board spec, and print the ELF's path."""
    plan = _plan(build_name, spec, spec_dir, package, bin_, features, profile)
    click.echo(str(cargo_build(plan)))


def _holder_text(holder: Holder | None) -> str:
    return f"in use by {describe_holder(holder)}" if holder is not None else "free"


def _ask_board(found: list[boards.Candidate]) -> boards.Candidate:
    """A numbered prompt on the terminal: a number or a board's name."""
    _say("Several boards fit:")
    for i, c in enumerate(found, 1):
        tags = f"tags {' '.join(sorted(c.board.tags))}" if c.board.tags else ""
        details = [c.port, c.board.spec or "", tags, c.board.description, _holder_text(c.holder)]
        _say(f"  {i}) ", (c.board.name, "bold"), "  " + "  ".join(d for d in details if d))
    by_name = {c.board.name: c for c in found}
    while True:
        answer = click.prompt(f"Board (1-{len(found)} or a name)", err=True).strip()
        if answer.isdigit() and 1 <= int(answer) <= len(found):
            return found[int(answer) - 1]
        if answer in by_name:
            return by_name[answer]
        _say(f"  not one of the boards above: {answer}")


def _interactive() -> bool:
    return sys.stdin.isatty()


@contextlib.contextmanager
def _on_board(
    verb: str,
    build_name: str | None,
    spec: str | None,
    spec_dir: Path | None,
    package: str | None,
    bin_: str | None,
    features: tuple[str, ...],
    profile: str | None,
    board_name: str | None,
    tags: tuple[str, ...],
    wait: bool,
) -> Iterator[tuple[Path, str, boards.Leased]]:
    """Build the named build (or for the spec) and hold a board with its spec and tags, as `deploy` and `monitor`
    choose it: yields the ELF, the chip and the leased board. `verb` names the command in the lease's holder."""
    plan = _plan(build_name, spec, spec_dir, package, bin_, features, profile, tags)
    chip = plan.require_chip()
    spec_name = plan.spec.name
    bench = Bench.open(create=False)
    try:
        held = boards.borrowed(bench, spec_name, chip, plan.tags)
        if held is not None:
            if board_name is not None and board_name != held.board.name:
                raise EdeployError(f"running under a lease of board {held.board.name}, not {board_name}")
            _say("Board ", (held.board.name, "bold"), ", under the caller's lease")
            yield cargo_build(plan), chip, held
            return
        if board_name is not None:
            chosen = boards.named(bench, board_name, spec_name, chip, plan.tags)
        else:
            found = boards.candidates(bench, spec_name, chip, plan.tags)
            chosen = boards.choose(found, _ask_board if _interactive() else None)
        _say("Board ", (chosen.board.name, "bold"), f" on {chosen.port}")
        elf = cargo_build(plan)
        if plan.build:
            purpose = f"edeploy {verb} {plan.build} ({elf.name}, --spec {spec_name})"
        else:
            purpose = f"edeploy {verb} {elf.name} --spec {spec_name}"
        repo, worktree = repo_and_worktree()
        holder = holder_info(purpose=purpose, repo=repo, worktree=worktree)

        def on_wait(what: str, holders: list[tuple[str, Holder | None]]) -> None:
            who = "; ".join(describe_holder(h) for _, h in holders)
            _say(f"waiting for {what} ({who})")

        try:
            with boards.leased(bench, chosen.board, holder, wait=wait, on_wait=on_wait) as target:
                yield elf, chip, target
        except Busy as e:
            raise Busy(f"{e}. Pass --wait to wait") from None
    finally:
        bench.close()


def _board_options(f: F) -> F:
    """The options `deploy` and `monitor` share: which board."""
    board = click.option("--board", "board_name", metavar="NAME", help="Use this board; it must have the spec")
    tag = click.option(
        "--tag",
        "tags",
        metavar="TAG",
        multiple=True,
        help="Use only a board with this tag, as well as the build's tags (repeat for more)",
    )
    wait = click.option("--wait", is_flag=True, help="Wait for the board if it's in use, instead of failing")
    return board(tag(wait(f)))


@cli.command()
@_build_options
@_board_options
@click.option(
    "--monitor/--no-monitor", default=True, help="Show the firmware's logs after flashing, or flash, reset and exit"
)
@click.option("--allow-erase-all", is_flag=True, help="Let probe-rs erase a locked (read-protected) chip")
def deploy(
    build_name: str | None,
    spec: str | None,
    spec_dir: Path | None,
    package: str | None,
    bin_: str | None,
    features: tuple[str, ...],
    profile: str | None,
    board_name: str | None,
    tags: tuple[str, ...],
    wait: bool,
    monitor: bool,
    allow_erase_all: bool,
) -> None:
    """Build the project's build NAME (or for a board spec), flash a bench board with its spec, reset it and show its
    logs.

    Only boards whose spec in probectl's inventory is the build's, and that have every tag the build and --tag ask
    for, are used. With several, a person is asked (or name one with --board). Under a lease the caller holds
    (probectl run), its board is used.
    """
    on_board = _on_board("deploy", build_name, spec, spec_dir, package, bin_, features, profile, board_name, tags, wait)
    with on_board as (elf, chip, target):
        if monitor:
            probe_rs.run(elf, chip, target.selector, allow_erase_all=allow_erase_all, env=target.env)
        else:
            probe_rs.flash(elf, chip, target.selector, allow_erase_all=allow_erase_all, env=target.env)


@cli.command()
@_build_options
@_board_options
def monitor(
    build_name: str | None,
    spec: str | None,
    spec_dir: Path | None,
    package: str | None,
    bin_: str | None,
    features: tuple[str, ...],
    profile: str | None,
    board_name: str | None,
    tags: tuple[str, ...],
    wait: bool,
) -> None:
    """Build the project's build NAME (or for a board spec) as deploy does, and show a bench board's logs without
    flashing or resetting it.

    The board is chosen as for deploy. Build with the options the firmware on the board was deployed with: probe-rs
    decodes its logs with the ELF.
    """
    on_board = _on_board(
        "monitor", build_name, spec, spec_dir, package, bin_, features, profile, board_name, tags, wait
    )
    with on_board as (elf, chip, target):
        probe_rs.attach(elf, chip, target.selector, env=target.env)


def main(argv: Sequence[str] | None = None) -> int:
    """Run `edeploy`, returning its exit status."""
    reason = unsupported("edeploy")
    if reason is not None:
        print(reason, file=sys.stderr)
        return 1
    try:
        code = cli.main(args=list(argv) if argv is not None else None, prog_name="edeploy", standalone_mode=False)
    except click.ClickException as e:
        e.show()
        return e.exit_code
    except click.exceptions.Exit as e:
        return e.exit_code
    except click.Abort:
        _err("aborted")
        return 1
    except EdeployError as e:
        _err(str(e))
        return e.exit_status
    except BenchError as e:
        _err(str(e))
        return 1
    return code if isinstance(code, int) else 0


if __name__ == "__main__":
    sys.exit(main())
