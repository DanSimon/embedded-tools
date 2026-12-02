"""The probe-rs commands edeploy runs on a leased port: `download` (flash, then reset), `run` (flash, reset and show
the firmware's logs in one debug session) and `attach` (show the logs without flashing or resetting). The chip and
the probe are flags, which beat a probe-rs preset and the environment."""

from __future__ import annotations

import os
from collections.abc import Mapping

from edeploy.errors import EdeployError
from edeploy.runner import Echo, start, to_stderr, wait
from probectl import ProbeRs


def exe() -> str:
    """The probe-rs to run: the one probectl uses (`$PROBECTL_PROBE_RS`, else `probe-rs` on PATH)."""
    return ProbeRs().exe


def _argv(command: str, chip: str, selector: str, allow_erase_all: bool) -> list[str]:
    argv = [exe(), command, "--chip", chip, "--probe", selector, "--non-interactive"]
    if allow_erase_all:
        argv.append("--allow-erase-all")
    return argv


def download_command(
    elf: str | os.PathLike[str], chip: str, selector: str, *, reset: bool = True, allow_erase_all: bool = False
) -> list[str]:
    """The `probe-rs download` command line."""
    argv = _argv("download", chip, selector, allow_erase_all)
    if reset:
        argv.append("--reset")
    return [*argv, str(elf)]


def run_command(elf: str | os.PathLike[str], chip: str, selector: str, *, allow_erase_all: bool = False) -> list[str]:
    """The `probe-rs run` command line."""
    return [*_argv("run", chip, selector, allow_erase_all), str(elf)]


def attach_command(elf: str | os.PathLike[str], chip: str, selector: str) -> list[str]:
    """The `probe-rs attach` command line."""
    return [*_argv("attach", chip, selector, allow_erase_all=False), str(elf)]


def flash(
    elf: str | os.PathLike[str],
    chip: str,
    selector: str,
    *,
    reset: bool = True,
    allow_erase_all: bool = False,
    env: Mapping[str, str] | None = None,
    echo: Echo | None = to_stderr,
) -> None:
    """Flash `elf` to the `chip` on the port at `selector`, and reset it unless `reset` is False. `env` is set for
    probe-rs without being echoed (a lease's variables). Ctrl-C is raised once probe-rs has exited."""
    argv = download_command(elf, chip, selector, reset=reset, allow_erase_all=allow_erase_all)
    code, interrupted = wait(start(argv, quiet_env=env, echo=echo))
    if interrupted:
        raise KeyboardInterrupt
    if code != 0:
        raise EdeployError(f"probe-rs download failed (exit status {code})")


def run(
    elf: str | os.PathLike[str],
    chip: str,
    selector: str,
    *,
    allow_erase_all: bool = False,
    env: Mapping[str, str] | None = None,
    echo: Echo | None = to_stderr,
) -> None:
    """Flash `elf`, reset the chip and show its logs until the firmware stops or Ctrl-C, which ends it without an
    error. `env` is as for `flash`."""
    argv = run_command(elf, chip, selector, allow_erase_all=allow_erase_all)
    code, interrupted = wait(start(argv, quiet_env=env, echo=echo))
    if code != 0 and not interrupted:
        raise EdeployError(f"probe-rs run failed (exit status {code})")


def attach(
    elf: str | os.PathLike[str],
    chip: str,
    selector: str,
    *,
    env: Mapping[str, str] | None = None,
    echo: Echo | None = to_stderr,
) -> None:
    """Show the logs of the firmware running on the chip, without flashing or resetting it, until it stops or Ctrl-C,
    which ends it without an error. `elf` must be the firmware on the chip: probe-rs finds the RTT block and decodes
    defmt with it. `env` is as for `flash`."""
    argv = attach_command(elf, chip, selector)
    code, interrupted = wait(start(argv, quiet_env=env, echo=echo))
    if code != 0 and not interrupted:
        raise EdeployError(f"probe-rs attach failed (exit status {code})")
