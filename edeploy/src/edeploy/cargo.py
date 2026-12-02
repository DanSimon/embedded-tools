"""Running a build plan's `cargo build`, taking the firmware's ELF path from cargo's JSON messages rather than
guessing it from the target directory, profile and bin name, then the project's post-build command on that ELF."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from edeploy.errors import EdeployError
from edeploy.plan import BuildPlan
from edeploy.runner import Echo, start, to_stderr

BUILD_VAR = "EDEPLOY_BUILD"
PACKAGE_VAR = "EDEPLOY_PACKAGE"
BIN_VAR = "EDEPLOY_BIN"
FEATURES_VAR = "EDEPLOY_FEATURES"


@dataclass(frozen=True)
class _Bin:
    name: str
    executable: Path
    manifest: Path | None


def build(plan: BuildPlan, *, echo: Echo | None = to_stderr) -> Path:
    """Run `plan`'s build in its root, then its post-build command (if any) on the bin it built, and return that
    bin's path. Warnings and errors go to standard error as cargo renders them; so does the command's output."""
    found = _cargo(plan, echo)
    if plan.post_build:
        _post_build(plan, found, echo)
    return found.executable


def _cargo(plan: BuildPlan, echo: Echo | None) -> _Bin:
    process = start(plan.command(), env=plan.env, cwd=plan.root, stdout=subprocess.PIPE, echo=echo)
    bins: dict[str, _Bin] = {}
    with process:
        assert process.stdout is not None
        for line in process.stdout:
            message = _message(line)
            if message is None:
                sys.stderr.write(line)
                continue
            found = _bin(message)
            if found is not None:
                bins[found.name] = found
    if process.returncode != 0:
        raise EdeployError(f"cargo build failed (exit status {process.returncode})")
    if not bins:
        raise EdeployError("the build made no bin: is this a binary package? Name it with --package")
    if len(bins) > 1:
        raise EdeployError(f"the build made several bins ({', '.join(sorted(bins))}): name one with --bin")
    return next(iter(bins.values()))


def _post_build(plan: BuildPlan, found: _Bin, echo: Echo | None) -> None:
    """Run the post-build command in the root with the ELF's path last; its standard output goes to standard error,
    so a caller's standard output holds only results."""
    argv = [*plan.post_build, str(found.executable.resolve())]
    env = {
        **plan.env,
        **({BUILD_VAR: plan.build} if plan.build is not None else {}),
        PACKAGE_VAR: plan.package or _package_name(found),
        BIN_VAR: found.name,
        FEATURES_VAR: ",".join(plan.features),
    }
    # An inherited EDEPLOY_BUILD would name a build this isn't.
    unset = [BUILD_VAR] if plan.build is None else []
    process = start(argv, env=env, cwd=plan.root, stdout=subprocess.PIPE, echo=echo, unset=unset)
    with process:
        assert process.stdout is not None
        for line in process.stdout:
            sys.stderr.write(line)
    if process.returncode != 0:
        raise EdeployError(f"post-build step failed (exit status {process.returncode}): {shlex.join(argv)}")


def _package_name(found: _Bin) -> str:
    """The `[package] name` of the manifest cargo built the bin from."""
    if found.manifest is None:
        raise EdeployError(f"cargo didn't say which package bin {found.name} is from: name it with --package")
    try:
        name = tomllib.loads(found.manifest.read_text()).get("package", {}).get("name")
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise EdeployError(f"{found.manifest}: can't read the package's name: {e}") from None
    if not isinstance(name, str):
        raise EdeployError(f"{found.manifest}: no [package] name")
    return name


def _message(line: str) -> dict[str, Any] | None:
    if not line.startswith("{"):
        return None
    try:
        message = json.loads(line)
    except json.JSONDecodeError:
        return None
    return message if isinstance(message, dict) else None


def _bin(message: dict[str, Any]) -> _Bin | None:
    """The name, executable and manifest of a bin target's artifact message, or None for any other message."""
    if message.get("reason") != "compiler-artifact":
        return None
    target = message.get("target") or {}
    executable = message.get("executable")
    if "bin" not in (target.get("kind") or []) or not executable:
        return None
    manifest = message.get("manifest_path")
    return _Bin(str(target.get("name")), Path(executable), Path(manifest) if manifest else None)
