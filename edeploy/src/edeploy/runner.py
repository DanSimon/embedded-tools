"""Running a child command the way edeploy shows it: echoed first as a `+ …` line, with the variables edeploy set, so
a person can copy and run it by hand."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import IO, Any

from edeploy.errors import EdeployError

Echo = Callable[[str], None]
"""Where the `+ …` lines go."""


def to_stderr(line: str) -> None:
    """The default echo: the line on standard error, so standard output holds only results."""
    print(line, file=sys.stderr, flush=True)


def command_line(argv: Sequence[str], env: Mapping[str, str] | None = None) -> str:
    """The `+ …` line for `argv` run with `env` set."""
    assigns = [f"{name}={shlex.quote(value)}" for name, value in (env or {}).items()]
    return "+ " + " ".join([*assigns, shlex.join(argv)])


def start(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    stdout: int | IO[Any] | None = None,
    echo: Echo | None = to_stderr,
    quiet_env: Mapping[str, str] | None = None,
    unset: Iterable[str] = (),
) -> subprocess.Popen[str]:
    """Echo `argv`, then start it with `env` set over the inherited environment (less the variables in `unset`), in
    `cwd` (shown on the line when it isn't the working directory). `quiet_env` is set too but left off the line: what
    only matters inside a lease."""
    if echo is not None:
        line = command_line(argv, env)
        if cwd is not None and Path(cwd).resolve() != Path.cwd().resolve():
            line += f"  (in {cwd})"
        echo(line)
    child_env = {**os.environ, **(quiet_env or {}), **(env or {})}
    for name in unset:
        child_env.pop(name, None)
    try:
        return subprocess.Popen(
            list(argv),
            env=child_env,
            cwd=cwd,
            stdout=stdout,
            text=True,
            encoding="utf-8",
        )
    except FileNotFoundError:
        raise EdeployError(f"{argv[0]} isn't installed (not found on PATH)") from None
    except OSError as e:
        raise EdeployError(f"can't run {argv[0]}: {e.strerror or e}") from None


def wait(process: subprocess.Popen[str]) -> tuple[int, bool]:
    """Wait for `process` to exit, through any Ctrl-C (the child got the same SIGINT, and a lease must outlast it).
    Returns its exit status and whether Ctrl-C was pressed."""
    interrupted = False
    while True:
        try:
            return process.wait(), interrupted
        except KeyboardInterrupt:
            interrupted = True
