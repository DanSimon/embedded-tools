"""The `hwi` command: `hwi publish` turns the complete runs in a commit's result file into GitHub commit statuses."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from probectl.support import unsupported
from pytest_hwi.github import (
    MAX_DESCRIPTION,
    GitHubError,
    api_base,
    find_token,
    parse_remote,
    set_status,
    token_hint,
)
from pytest_hwi.gitutil import git
from pytest_hwi.results import (
    DEFAULT_CONTEXT,
    DEFAULT_RESULTS,
    DEFAULT_RESULTS_TEXT,
    FORMAT,
    UnsafeResultError,
    newer_format,
    read_own,
    results_path,
    status_groups,
)

#: What to do when no complete run can be published.
RUN_HINT = "Run the full hardware suite on a clean tree at this commit, then publish again"
#: Commit status state for each recorded outcome.
STATES = {"passed": "success", "failed": "failure"}


class CliError(Exception):
    """A user-facing error: printed, and the command exits non-zero."""


def main(argv: Sequence[str] | None = None) -> int:
    """Run the `hwi` command and return its exit code."""
    reason = unsupported("hwi")
    if reason is not None:
        print(reason, file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(prog="hwi", description="pytest-hwi tools")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    pub = commands.add_parser("publish", help="set commit statuses from a complete run's result file")
    pub.add_argument("--commit", default="HEAD", help="commit to publish (default: HEAD)")
    pub.add_argument(
        "--results",
        help=f"result file path; {{commit}} becomes the commit hash (default: hwi_results, else {DEFAULT_RESULTS_TEXT})",
    )
    pub.add_argument("--context", help="commit status context; rig statuses are CONTEXT/RIG (default: hwi_context)")
    args = parser.parse_args(argv)
    if args.command != "publish":
        parser.print_help()
        return 2
    try:
        publish(commit=args.commit, results=args.results, context=args.context)
    except CliError as e:
        print(f"hwi publish: {e}", file=sys.stderr)
        return 1
    return 0


def publish(*, commit: str, results: str | None, context: str | None, cwd: Path | None = None) -> None:
    """Set one commit status per complete group recorded in `commit`'s result file (never its narrowed runs)."""
    here = cwd or Path.cwd()
    root_text = git(here, "rev-parse", "--show-toplevel")
    if root_text is None:
        raise CliError("not inside a git repository")
    root = Path(root_text)
    sha = git(root, "rev-parse", "--verify", "-q", f"{commit}^{{commit}}")
    if sha is None:
        raise CliError(f"unknown commit {commit!r}")
    ini = read_ini(root)
    context = context or ini.get("hwi_context") or DEFAULT_CONTEXT
    # --results is a path argument, so relative to the current directory; hwi_results is relative to the
    # repository's top level, as when pytest writes it.
    template = str(here / os.path.expanduser(results)) if results else ini.get("hwi_results") or DEFAULT_RESULTS
    path = results_path(template, sha, here)
    if path is None:
        raise CliError("can't find the repository's git directory")
    document = load_result(path, sha)
    groups = status_groups(document, context)
    if not groups:
        narrowed = document.get("narrowed")
        if isinstance(narrowed, list) and narrowed and isinstance(narrowed[-1], dict):
            latest = narrowed[-1]
            why = (latest.get("reasons") or ["no reason recorded"])[0]
            raise CliError(
                f"only narrowed runs are recorded for {sha[:12]} (the latest at {latest.get('finished')}: {why}). "
                f"{RUN_HINT}"
            )
        raise CliError(f"{path} records no status groups, so there's nothing to publish")

    remote_url = git(root, "remote", "get-url", "origin")
    if remote_url is None:
        raise CliError("this repository has no `origin` remote")
    repo = parse_remote(remote_url)
    if repo is None:
        raise CliError(f"can't tell the GitHub owner and repo from origin ({remote_url})")
    try:
        api = api_base(repo)
    except GitHubError as e:
        raise CliError(str(e)) from None
    token = find_token(api)
    if token is None:
        raise CliError(f"no token for {api}: {token_hint(api)}")

    for status_context, group in groups:
        state = STATES.get(group.get("outcome", ""), "failure")
        description = describe(group)
        try:
            set_status(repo, api, token, sha, state=state, context=status_context, description=description)
        except GitHubError as e:
            raise CliError(f"setting {status_context} on {sha[:12]} failed: {e}") from None
        earlier = group.get("finished")
        if earlier is not None and document.get("finished") not in (None, earlier):
            print(f"{status_context}: {state} ({description}), from an earlier run at {earlier}")
        else:
            print(f"{status_context}: {state} ({description})")
    print(f"published {len(groups)} status(es) on {repo.owner}/{repo.name}@{sha[:12]}")


def read_ini(root: Path) -> dict[str, str]:
    """Return the `hwi_*` string options from `[tool.pytest.ini_options]` (or `[tool.pytest]`) in root's pyproject."""
    try:
        data = tomllib.loads((root / "pyproject.toml").read_text())
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise CliError(f"can't read {root / 'pyproject.toml'}: {e}") from None
    pytest_table = data.get("tool", {}).get("pytest", {})
    options: dict[str, str] = {}
    for table in (pytest_table, pytest_table.get("ini_options", {})):  # ini_options wins
        for key in ("hwi_results", "hwi_context"):
            if isinstance(table.get(key), str):
                options[key] = table[key]
    return options


def load_result(path: Path, sha: str) -> dict[str, Any]:
    """Load the result file for `sha`, or explain why there's none to publish.

    A file the user doesn't own, or that others can write, is refused: someone else could have planted it. So is one
    a newer pytest-hwi wrote, which this version could misread.
    """
    try:
        document = json.loads(read_own(path))
    except FileNotFoundError:
        raise CliError(f"no result file for {sha[:12]} at {path}. {RUN_HINT}") from None
    except UnsafeResultError as e:
        raise CliError(f"not publishing {path}: {e}. {RUN_HINT}") from None
    except (OSError, ValueError) as e:
        raise CliError(f"can't read the result file {path}: {e}") from None
    if not isinstance(document, dict) or document.get("commit") != sha:
        recorded = document.get("commit") if isinstance(document, dict) else None
        raise CliError(f"{path} is for commit {str(recorded)[:12]}, not {sha[:12]}. {RUN_HINT}")
    found = newer_format(document)
    if found is not None:
        raise CliError(
            f"{path} was written by a newer pytest-hwi (format {found}; this one reads up to {FORMAT}), "
            "so it isn't published. Upgrade pytest-hwi to publish it"
        )
    return document


def describe(group: Mapping[str, Any]) -> str:
    """Return a status description like `6 passed, 1 failed: test_boots[nrf52833]`, within GitHub's limit."""
    if not any(group.get(key) for key in ("passed", "failed", "skipped")):
        return "complete run; no tests without a rig"
    counts = [f"{group.get('passed', 0)} passed"]
    for key in ("failed", "skipped"):
        if group.get(key):
            counts.append(f"{group[key]} {key}")
    text = ", ".join(counts)
    failures = [str(nodeid).split("::", 1)[-1] for nodeid in group.get("failures") or []]
    if failures:
        text += ": " + ", ".join(failures)
    if len(text) > MAX_DESCRIPTION:
        text = text[: MAX_DESCRIPTION - 1] + "…"
    return text
