"""Deciding whether a session was (or would be) a complete or a narrowed run of a commit, and recording it in the
commit's result file."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from probectl.errors import BenchError
from pytest_hwi.collection import item_rigs
from pytest_hwi.gitutil import git, git_raw
from pytest_hwi.results import (
    FAILED,
    PASSED,
    SKIPPED,
    Group,
    NewerFormatError,
    add_narrowed,
    build_groups,
    merge_complete,
    narrowed_entry,
    results_path,
    stamp,
    update_result,
)

#: Why a session outside a git repository (or before its first commit) isn't a complete run.
NO_COMMIT = "not in a git repository with a commit"
#: Why a pytest-xdist session pytest-hwi didn't schedule isn't a complete run.
XDIST_REASON = "the run used pytest-xdist (-n) outside hwi_paths, so pytest-hwi didn't schedule it"


@dataclass
class Reasons:
    """Why a session isn't a complete run: what narrowed its selection, and what keeps it from describing a commit.

    Only narrowing reasons → a narrowed run, which is recorded as such. Any invalid reason → nothing is recorded.
    """

    narrowing: list[str] = field(default_factory=list)
    invalid: list[str] = field(default_factory=list)

    def all(self) -> list[str]:
        """Every reason, narrowing first."""
        return [*self.narrowing, *self.invalid]


@dataclass
class TreeState:
    """The commit checked out, and whether the working tree was clean, at one point in the session."""

    commit: str | None
    clean: bool

    @classmethod
    def read(cls, root: Path) -> TreeState:
        """Read the state of the git tree containing `root`."""
        commit = git(root, "rev-parse", "--verify", "-q", "HEAD")
        # Untracked files count whatever the user's status.showUntrackedFiles says.
        porcelain = git_raw(root, "status", "--porcelain", "--untracked-files=normal") if commit else None
        return cls(commit, porcelain == "")


@dataclass
class Recorder:
    """Collects test outcomes during a session, and at the end records a complete run or says why it isn't one."""

    config: pytest.Config
    #: Whether pytest-hwi schedules this pytest-xdist run (the controller collected), so it can be complete.
    scheduled: bool = False
    #: Tree state at session start.
    start: TreeState | None = None
    #: Each test's outcome so far, by node ID.
    outcomes: dict[str, str] = field(default_factory=dict)
    #: Tests whose teardown has finished.
    finished: set[str] = field(default_factory=set)
    #: Collectors that failed to collect.
    collect_errors: int = 0
    #: Collectors skipped at collection (a module-level skip, `pytest.importorskip`), by node ID, with the reason.
    collect_skips: dict[str, str] = field(default_factory=dict)
    #: Lines for the terminal summary.
    summary: list[str] = field(default_factory=list)
    #: Why a complete run's result couldn't be written, which fails the session.
    error: str | None = None

    def session_start(self) -> None:
        """Note the commit and tree state the run starts on."""
        self.start = TreeState.read(self.config.rootpath)

    def collect_report(self, report: pytest.CollectReport) -> None:
        """Count a collection error, and note a collector skipped at collection: its tests never ran."""
        if report.failed:
            self.collect_errors += 1
        elif report.skipped:
            longrepr = report.longrepr
            reason = longrepr[2] if isinstance(longrepr, tuple) else str(longrepr)
            self.collect_skips[report.nodeid] = reason.removeprefix("Skipped: ")

    def test_report(self, report: pytest.TestReport) -> None:
        """Fold one phase report into its test's outcome."""
        previous = self.outcomes.get(report.nodeid, PASSED)
        if report.failed or previous == FAILED:
            self.outcomes[report.nodeid] = FAILED
        elif report.skipped or previous == SKIPPED:
            self.outcomes[report.nodeid] = SKIPPED
        else:
            self.outcomes[report.nodeid] = PASSED
        if report.when == "teardown":
            self.finished.add(report.nodeid)

    def session_finish(
        self,
        session: pytest.Session,
        selected_rigs: frozenset[str],
        rigs_with_deselected_tests: Iterable[str],
        other_deselected: int,
    ) -> None:
        """Record a complete or narrowed run in the commit's result file, else note why not (when it's relevant).

        A `--collect-only` session runs no tests, so it records nothing and says nothing.
        """
        if hasattr(self.config, "workerinput") or self.config.option.collectonly:
            return
        items = list(session.items)
        reasons = self._incomplete_reasons(items, other_deselected)
        relevant = self._relevant(items)
        if reasons.invalid or (reasons.narrowing and not relevant):
            if relevant:
                self.summary.append("pytest-hwi: no result written, as this wasn't a complete run:")
                self.summary.extend(f"  - {reason}" for reason in reasons.all())
            return
        assert self.start is not None and self.start.commit is not None
        commit = self.start.commit
        path = results_path(self.config.getini("hwi_results"), commit, self.config.rootpath)
        if path is None:
            self.error = "pytest-hwi: ERROR: couldn't find the git repository to write the result file in"
            return
        tests = [(item.nodeid, item_rigs(item), self.outcomes.get(item.nodeid, PASSED)) for item in items]
        if reasons.narrowing:
            self._record_narrowed(path, commit, tests, selected_rigs, reasons.narrowing)
        else:
            self._record_complete(path, commit, tests, selected_rigs, set(rigs_with_deselected_tests))

    def _record_complete(
        self,
        path: Path,
        commit: str,
        tests: list[tuple[str, frozenset[str], str]],
        selected_rigs: frozenset[str],
        blocked: set[str],
    ) -> None:
        no_rig, rigs = build_groups(tests, selected_rigs, blocked)
        when = stamp()
        old = self._update(
            path, commit, lambda existing: merge_complete(existing, commit, selected_rigs, no_rig, rigs, when)
        )
        if old is None:
            return
        context = self.config.getini("hwi_context")
        recorded = ", ".join(
            [f"{context} {no_rig.outcome}", *(f"{context}/{name} {group.outcome}" for name, group in rigs.items())]
        )
        line = f"pytest-hwi: recorded {commit[:12]} ({recorded}) in {path}"
        kept = {name: group for name, group in (old.get("rigs") or {}).items() if name not in rigs}
        if kept:
            line += "; kept from earlier runs: " + ", ".join(
                f"{context}/{name} {group.get('outcome')} ({_when(group)})" for name, group in sorted(kept.items())
            )
        self.summary.append(line)
        self.summary.append("pytest-hwi: run `hwi publish` to set the commit statuses")
        for rig in sorted(blocked & selected_rigs):
            self.summary.append(f"pytest-hwi: {context}/{rig} not recorded: tests using {rig} need rigs not selected")

    def _record_narrowed(
        self,
        path: Path,
        commit: str,
        tests: list[tuple[str, frozenset[str], str]],
        selected_rigs: frozenset[str],
        reasons: list[str],
    ) -> None:
        # What this run covered: every rig a test used, with no rule that every test using it ran.
        no_rig, rigs = build_groups(tests, selected_rigs, ())
        entry = narrowed_entry(selected_rigs, reasons, no_rig, rigs, stamp())
        if self._update(path, commit, lambda existing: add_narrowed(existing, commit, entry)) is None:
            return
        context = self.config.getini("hwi_context")
        groups: list[tuple[str, Group]] = (
            [(context, no_rig)] if no_rig.passed or no_rig.failed or no_rig.skipped else []
        )
        groups += [(f"{context}/{name}", group) for name, group in rigs.items()]
        recorded = ", ".join(f"{name} {group.outcome}: {group.counts()}" for name, group in groups)
        self.summary.append(
            f"pytest-hwi: recorded a narrowed run of {commit[:12]} ({recorded or 'no tests'}) in {path}; "
            "hwi publish won't post it, as this wasn't a complete run:"
        )
        self.summary.extend(f"  - {reason}" for reason in reasons)

    def _update(
        self, path: Path, commit: str, change: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Merge into the result file, returning the document it held, or None with `error` set."""
        try:
            old, _, replaced = update_result(path, commit, change)
        except NewerFormatError as e:
            self.error = f"pytest-hwi: ERROR: {path} was written by a newer pytest-hwi ({e}); not changed"
            return None
        except (OSError, BenchError) as e:
            self.error = f"pytest-hwi: ERROR: couldn't write the result file {path}: {e}"
            return None
        if replaced:
            self.summary.append(f"pytest-hwi: replaced {path}, as {replaced}")
        return old

    def preview(
        self,
        items: list[pytest.Item],
        selected_rigs: frozenset[str],
        rig_deselected: Sequence[pytest.Item],
        other_deselected: int,
    ) -> list[str]:
        """Say whether running the selected `items` now would be a complete run, and which statuses it would record.

        Leaves out what only a run can tell (every test finishing). `rig_deselected` are the tests rig selection
        leaves out. Runs nothing.
        """
        reasons = self._before_run_reasons(items, other_deselected)
        tree = TreeState.read(self.config.rootpath)
        if tree.commit is None:
            reasons.invalid.append(NO_COMMIT)
        elif not tree.clean:
            reasons.invalid.append("the working tree isn't clean (see `git status`)")
        if reasons.invalid or (reasons.narrowing and not self._relevant(items)):
            return [
                "this wouldn't be a complete run, so it would record nothing:",
                *(f"  - {r}" for r in reasons.all()),
            ]
        if reasons.narrowing:
            return [
                "this wouldn't be a complete run, so it would record a narrowed result, which hwi publish doesn't post:",
                *(f"  - {r}" for r in reasons.narrowing),
            ]
        context = self.config.getini("hwi_context")
        blocked: set[str] = set()
        for item in rig_deselected:
            blocked |= item_rigs(item)
        tests = [(item.nodeid, item_rigs(item), PASSED) for item in items]
        _, rigs = build_groups(tests, selected_rigs, blocked)
        statuses = [context, *(f"{context}/{rig}" for rig in rigs)]
        lines = [f"this would be a complete run, recording {', '.join(statuses)}"]
        for rig in sorted(blocked & selected_rigs):
            test = next(item for item in rig_deselected if rig in item_rigs(item))
            missing = ", ".join(sorted(item_rigs(test) - selected_rigs))
            lines.append(f"{context}/{rig} wouldn't be recorded: {test.nodeid} also needs {missing}")
        return lines

    def _before_run_reasons(self, items: list[pytest.Item], other_deselected: int) -> Reasons:
        """Why the session can't be a complete run, from its options and collection alone."""
        config = self.config
        reasons = Reasons()
        paths = self._paths_reason()
        if paths:
            reasons.narrowing.append(paths)
        flags = [
            flag
            for flag, dest in (("--lf", "lf"), ("--sw", "stepwise"), ("--sw-skip", "stepwise_skip"))
            if config.getoption(dest, False)
        ]
        if config.getoption("ignore", None) or config.getoption("ignore_glob", None):
            flags.append("--ignore")
        if flags:
            reasons.narrowing.append(f"the run was narrowed by {', '.join(flags)}")
        if other_deselected:
            reasons.narrowing.append(f"{other_deselected} test(s) deselected by -k, -m, --deselect or similar")
        for nodeid, why in sorted(self.collect_skips.items()):
            reasons.narrowing.append(
                f"{nodeid or 'the session'} was skipped at collection ({why}), so its tests didn't run"
            )
        if self.collect_errors:
            reasons.invalid.append(f"{self.collect_errors} collection error(s)")
        if config.pluginmanager.hasplugin("dsession") and not self.scheduled:
            reasons.invalid.append(XDIST_REASON)
        elif not items:
            reasons.invalid.append("no tests were selected")
        return reasons

    def _incomplete_reasons(self, items: list[pytest.Item], other_deselected: int) -> Reasons:
        """Why the finished session wasn't a complete run: the reasons from before the run, then the run's own."""
        reasons = self._before_run_reasons(items, other_deselected)
        if items and XDIST_REASON not in reasons.invalid:
            unfinished = sum(1 for item in items if item.nodeid not in self.finished)
            if unfinished:
                reasons.invalid.append(
                    f"{unfinished} of {len(items)} selected tests didn't run to the end (-x, Ctrl-C, ...)"
                )
        start = self.start
        if start is None or start.commit is None:
            reasons.invalid.append(NO_COMMIT)
        else:
            end = TreeState.read(self.config.rootpath)
            if end.commit != start.commit:
                reasons.invalid.append("HEAD moved during the run")
            if not start.clean or not end.clean:
                when = " and ".join(w for w, s in (("start", start), ("end", end)) if not s.clean)
                reasons.invalid.append(f"the working tree wasn't clean at the {when} (see `git status`)")
        return reasons

    def _paths_reason(self) -> str | None:
        """Say how the session's paths differ from `hwi_paths`, or return None if they match exactly."""
        config = self.config
        args = list(config.args)
        if any("::" in arg for arg in args):
            return "the run named individual tests (`::`)"
        got = {_resolve(config.invocation_params.dir, arg) for arg in args}
        want = {_resolve(config.rootpath, p) for p in config.getini("hwi_paths")}
        if got == want:
            return None
        return f"the run's paths ({self._show(got)}) aren't exactly hwi_paths ({self._show(want)})"

    def _show(self, paths: set[Path]) -> str:
        root = self.config.rootpath
        return ", ".join(sorted(os.path.relpath(p, root) for p in paths))

    def _relevant(self, items: list[pytest.Item]) -> bool:
        """Whether this session touched hardware tests, so an incomplete run is worth mentioning."""
        return any(item_rigs(item) for item in items) or touches_hwi_paths(self.config)


def _when(group: dict[str, Any]) -> str:
    """When and where a group was recorded, as `2026-11-23T13:40:22Z on bench`."""
    return f"{group.get('finished', 'unknown time')} on {group.get('host', 'unknown host')}"


def touches_hwi_paths(config: pytest.Config) -> bool:
    """Whether the session's paths overlap `hwi_paths` (one inside the other), so it may run hardware tests."""
    hw = [p for p in (_resolve(config.rootpath, p) for p in config.getini("hwi_paths")) if p.exists()]
    args = [_resolve(config.invocation_params.dir, arg.split("::")[0]) for arg in config.args]
    return any(a.is_relative_to(h) or h.is_relative_to(a) for a in args for h in hw)


def _resolve(base: Path, path: str) -> Path:
    return (base / path).resolve()
