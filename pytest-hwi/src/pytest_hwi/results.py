"""Result files: what complete and narrowed runs record per status group, and how one commit's file is merged,
written and read back."""

from __future__ import annotations

import json
import os
import socket
import stat
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from probectl.locks import Locks, holder_info
from pytest_hwi.gitutil import git

#: `hwi_results` when it's unset: the default location, `DEFAULT_RESULTS_TEXT`.
DEFAULT_RESULTS = ""
#: Where results go by default, as the docs and help put it: in the repository's git directory, shared by its
#: worktrees and private to its owner.
DEFAULT_RESULTS_TEXT = ".git/pytest-hwi/{commit}.json"
#: Default commit status context.
DEFAULT_CONTEXT = "hwi"
#: Outcome of one test, from all its phase reports.
PASSED, FAILED, SKIPPED = "passed", "failed", "skipped"
#: The result file format this version writes. A file without `format` is format 1.
FORMAT = 2
#: How many narrowed runs a commit's file keeps, the latest.
KEEP_NARROWED = 10


class UnsafeResultError(Exception):
    """A result file someone other than the user could have written; the message says why, for the user."""


class NewerFormatError(Exception):
    """A result file written by a newer pytest-hwi, which this version mustn't change or misread."""

    def __init__(self, found: int) -> None:
        super().__init__(f"format {found}")
        self.found = found


def results_path(template: str, commit: str, cwd: Path) -> Path | None:
    """Return the result file path for `commit` in the git repository containing `cwd`, or None outside one.

    `{commit}` in `template` becomes the commit hash, and `~` the home directory. A relative template is taken
    relative to the repository's top level (the worktree's, in a linked worktree). An empty one is the default,
    `pytest-hwi/{commit}.json` in the repository's common git directory.
    """
    if not template:
        # Relative to `cwd` when not absolute (`--path-format=absolute` needs git 2.31).
        common = git(cwd, "rev-parse", "--git-common-dir")
        return (cwd / common).resolve() / "pytest-hwi" / f"{commit}.json" if common else None
    path = Path(os.path.expanduser(template.replace("{commit}", commit)))
    if path.is_absolute():
        return path
    top = git(cwd, "rev-parse", "--show-toplevel")
    return Path(top) / path if top else None


def read_own(path: Path) -> str:
    """Return the text of `path`, refusing a file the user doesn't own or that others can write.

    Raises `UnsafeResultError` for such a file, and `OSError` (`FileNotFoundError` included) if it can't be read.
    The checks are on the file opened, so a swapped symlink or a rename can't slip another one in. It's opened
    non-blocking, so a FIFO in its place is refused rather than hanging.
    """
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise UnsafeResultError("it isn't a regular file")
        if hasattr(os, "geteuid") and info.st_uid != os.geteuid():
            raise UnsafeResultError(f"it belongs to another user (uid {info.st_uid}), so it can't be trusted")
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            mode = stat.filemode(info.st_mode)
            raise UnsafeResultError(f"it is writable by other users ({mode}); `chmod go-w` it if you trust it")
        return f.read().decode()


@dataclass
class Group:
    """Counts for one status group: the no-rig tests, or the tests using one rig."""

    passed: int = 0
    failed: int = 0
    skipped: int = 0
    #: Node IDs of the tests that failed or errored.
    failures: list[str] = field(default_factory=list)

    def add(self, nodeid: str, outcome: str) -> None:
        """Count one test's outcome."""
        if outcome == FAILED:
            self.failed += 1
            self.failures.append(nodeid)
        elif outcome == SKIPPED:
            self.skipped += 1
        else:
            self.passed += 1

    @property
    def outcome(self) -> str:
        """`passed` when nothing in the group failed or errored, else `failed`."""
        return FAILED if self.failed else PASSED

    def counts(self) -> str:
        """The group's counts, as `19 passed` or `3 passed, 1 failed, 2 skipped`."""
        parts = [f"{self.passed} passed"]
        parts += [f"{n} {what}" for n, what in ((self.failed, FAILED), (self.skipped, SKIPPED)) if n]
        return ", ".join(parts)

    def to_json(self) -> dict[str, Any]:
        """Return the group as stored in the result file."""
        return {
            "outcome": self.outcome,
            "passed": self.passed,
            "failed": self.failed,
            "skipped": self.skipped,
            "failures": list(self.failures),
        }


def build_groups(
    tests: Iterable[tuple[str, frozenset[str], str]],
    selected_rigs: Iterable[str],
    rigs_with_deselected_tests: Iterable[str],
) -> tuple[Group, dict[str, Group]]:
    """Return the no-rig group and the recordable rig groups, from `(nodeid, rig set, outcome)` per test.

    The no-rig group is always returned, empty when no test needs no rig, so every complete run records it.
    A rig is recordable when the run selected it, some test used it and no test using it was deselected.
    """
    blocked = set(rigs_with_deselected_tests)
    selected = set(selected_rigs) - blocked
    no_rig = Group()
    rigs: dict[str, Group] = {}
    for nodeid, rigset, outcome in tests:
        if not rigset:
            no_rig.add(nodeid, outcome)
        for rig in rigset & selected:
            rigs.setdefault(rig, Group()).add(nodeid, outcome)
    return no_rig, dict(sorted(rigs.items()))


def stamp() -> dict[str, str]:
    """When and where a run finished, as each group records it: `finished` (UTC) and `host`."""
    return {"finished": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "host": socket.gethostname()}


def merge_complete(
    existing: Mapping[str, Any],
    commit: str,
    selected_rigs: Iterable[str],
    no_rig: Group,
    rigs: Mapping[str, Group],
    when: Mapping[str, str],
) -> dict[str, Any]:
    """Return `existing` with a complete run merged in.

    The run's no-rig group and rig groups replace those groups; other rigs' groups from earlier complete runs, and
    the narrowed runs, are kept. The top-level `finished`, `host` and `selected_rigs` describe this run.
    """
    merged = dict(existing.get("rigs") or {})
    merged.update({name: {**group.to_json(), **when} for name, group in rigs.items()})
    document = {
        "format": FORMAT,
        "commit": commit,
        **when,
        "selected_rigs": sorted(selected_rigs),
        "no_rig": {**no_rig.to_json(), **when},
        "rigs": dict(sorted(merged.items())),
    }
    if existing.get("narrowed"):
        document["narrowed"] = existing["narrowed"]
    return document


def narrowed_entry(
    selected_rigs: Iterable[str],
    reasons: Iterable[str],
    no_rig: Group,
    rigs: Mapping[str, Group],
    when: Mapping[str, str],
) -> dict[str, Any]:
    """Return what a narrowed run records: when and where, what it selected, why it was narrowed, and its groups."""
    return {
        **when,
        "selected_rigs": sorted(selected_rigs),
        "reasons": list(reasons),
        "no_rig": no_rig.to_json(),
        "rigs": {name: group.to_json() for name, group in rigs.items()},
    }


def add_narrowed(existing: Mapping[str, Any], commit: str, entry: Mapping[str, Any]) -> dict[str, Any]:
    """Return `existing` with a narrowed run appended, keeping the latest `KEEP_NARROWED`, and the rest unchanged."""
    rest = {key: value for key, value in existing.items() if key not in ("format", "commit", "narrowed")}
    narrowed = [*(existing.get("narrowed") or []), dict(entry)][-KEEP_NARROWED:]
    return {"format": FORMAT, "commit": commit, **rest, "narrowed": narrowed}


def newer_format(document: Mapping[str, Any]) -> int | None:
    """The document's `format`, if it's newer than this version's, else None."""
    found = document.get("format")
    return found if isinstance(found, int) and not isinstance(found, bool) and found > FORMAT else None


def upgrade(document: Mapping[str, Any]) -> dict[str, Any]:
    """Return a format 1 or 2 document in format 2: a format 1 file's `finished` and `host` go on each group."""
    upgraded = dict(document)
    if "format" not in upgraded:
        when = {key: upgraded[key] for key in ("finished", "host") if upgraded.get(key) is not None}
        if isinstance(upgraded.get("no_rig"), dict):
            upgraded["no_rig"] = {**when, **upgraded["no_rig"]}
        upgraded["rigs"] = {name: {**when, **group} for name, group in (upgraded.get("rigs") or {}).items()}
        upgraded["format"] = FORMAT
    return upgraded


def load_for_update(path: Path, commit: str) -> tuple[dict[str, Any], str | None]:
    """Return `commit`'s document at `path` in this format, or an empty one and why the file there gets replaced.

    A missing file is empty with nothing to say. Raises `NewerFormatError` for a file a newer pytest-hwi wrote.
    """
    try:
        text = read_own(path)
    except FileNotFoundError:
        return {}, None
    except UnsafeResultError as e:
        return {}, str(e)
    except OSError as e:
        return {}, f"it couldn't be read ({e.strerror or e})"
    try:
        document = json.loads(text)
    except ValueError:
        return {}, "it isn't valid JSON"
    if not _well_formed(document):
        return {}, "it isn't a pytest-hwi result file"
    found = newer_format(document)
    if found is not None:
        raise NewerFormatError(found)
    if document.get("commit") != commit:
        return {}, f"it was for commit {str(document.get('commit'))[:12]}"
    return upgrade(document), None


def _well_formed(document: Any) -> bool:
    """Whether `document` has the shape of a result file, so merging into it can't fail."""
    if not isinstance(document, dict):
        return False
    found = document.get("format", 1)
    rigs = document.get("rigs", {})
    return (
        isinstance(found, int)
        and not isinstance(found, bool)
        and isinstance(document.get("no_rig"), dict | None)
        and isinstance(rigs, dict)
        and all(isinstance(group, dict) for group in rigs.values())
        and isinstance(document.get("narrowed", []), list)
    )


def update_result(
    path: Path, commit: str, change: Callable[[dict[str, Any]], dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    """Read `commit`'s result file, `change` it and write it back, holding a lock so writers of it can't interleave.

    Returns the document read (empty when there was none or it was replaced), the one written, and why an existing
    file was replaced, if it was. The lock is probectl's `hwi-results/<commit>`, in the user's own lock directory.
    Raises `NewerFormatError`, leaving the file alone, and `OSError` or probectl's `BenchError` if it can't lock or
    write.
    """
    with Locks() as locks:
        locks.acquire([f"hwi-results/{commit}"], holder_info(purpose="writing a pytest-hwi result"), wait=True)
        existing, replaced = load_for_update(path, commit)
        document = change(existing)
        write_atomic(path, document)
    return existing, document, replaced


def write_atomic(path: Path, document: Mapping[str, Any]) -> None:
    """Write `document` as JSON to `path` through a rename, so a reader never sees a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(document, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def status_groups(document: Mapping[str, Any], context: str) -> list[tuple[str, dict[str, Any]]]:
    """Return `(status context, group)` for each group a result document records: no-rig first, then rigs."""
    groups: list[tuple[str, dict[str, Any]]] = []
    if document.get("no_rig") is not None:
        groups.append((context, document["no_rig"]))
    for rig, group in (document.get("rigs") or {}).items():
        groups.append((f"{context}/{rig}", group))
    return groups
