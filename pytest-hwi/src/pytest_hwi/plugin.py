"""The pytest plugin: options, listing, selecting and checking rigs, ordering by rig, leases, running in parallel
under pytest-xdist, and recording runs."""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from probectl import BenchError, Busy, Holder, Lease, Locks, Resource, describe_holder, find_project, holder_info
from pytest_hwi._state import STATE_KEY, SessionState
from pytest_hwi.bench import (
    BenchRig,
    BenchWarning,
    close_session_bench,
    probe_rs_problem,
    ready_details,
    session_bench,
)
from pytest_hwi.collection import (
    RunSelection,
    item_rigs,
    order_by_rig,
    preview_cli,
    select_rigs,
    split_by_selection,
    wants_rig_list,
)
from pytest_hwi.gitutil import git
from pytest_hwi.holders import blockers_text, held_text, lock_text
from pytest_hwi.parallel import (
    Handoff,
    HwiScheduling,
    IdleItem,
    Partition,
    add_idle_item,
    footprint,
    header,
    lease_picks,
    partition,
)
from pytest_hwi.recording import Recorder, touches_hwi_paths
from pytest_hwi.results import DEFAULT_CONTEXT, DEFAULT_RESULTS, DEFAULT_RESULTS_TEXT
from pytest_hwi.rig import Rig, check, clear_registry, registered_rigs, try_bring_up

#: Name the per-session plugin object is registered under.
_SESSION_PLUGIN = "hwi-session"


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add the `--hwi-*` options and the `hwi_*` ini options."""
    group = parser.getgroup("hwi", "hardware integration tests (pytest-hwi)")
    group.addoption(
        "--hwi-rigs",
        default=None,
        metavar="RIGS",
        help="comma-separated rigs this machine has: only tests those rigs can run are selected. "
        "'none' selects only tests that need no rig, '?' lists the suite's rigs. Default: $HWI_RIGS, else every rig",
    )
    group.addoption(
        "--hwi-wait",
        action="store_true",
        default=False,
        help="wait for rigs another session holds, instead of stopping",
    )
    group.addoption(
        "--hwi-check",
        action="store_true",
        default=False,
        help="instead of running tests, lease the rigs the run would use, detect and verify each, and report. "
        "Exits 0 only if every one is ready",
    )
    group.addoption(
        "--hwi-keep-order", action="store_true", default=False, help="don't reorder tests to group them by rig"
    )
    parser.addini("hwi_paths", type="args", default=["hwtests"], help="paths a complete hardware run covers")
    parser.addini(
        "hwi_results",
        default=DEFAULT_RESULTS,
        help=f"result file of a complete run, relative to the repository's top level (default: {DEFAULT_RESULTS_TEXT})",
    )
    parser.addini(
        "hwi_context", default=DEFAULT_CONTEXT, help="commit status context; rig statuses are {context}/{rig}"
    )


def pytest_configure(config: pytest.Config) -> None:
    """Set up the session's state and register the per-session plugin."""
    listing = wants_rig_list(config.getoption("hwi_rigs"))
    checking = config.getoption("hwi_check") and not listing and not config.option.collectonly
    config.stash[STATE_KEY] = SessionState(listing_rigs=listing, checking=checking)
    config.pluginmanager.register(_HwiSession(config), _SESSION_PLUGIN)


@pytest.hookimpl(tryfirst=True)
def pytest_cmdline_main(config: pytest.Config) -> int | pytest.ExitCode | None:
    """Refuse `--hwi-check` under pytest-xdist."""
    if (
        config.getoption("hwi_check")
        and not wants_rig_list(config.getoption("hwi_rigs"))
        and not config.option.collectonly
        and _uses_xdist(config)
    ):
        raise pytest.UsageError("--hwi-check can't run under pytest-xdist: run it without -n")
    return None


def _show_rigs(session: pytest.Session) -> None:
    """Print the suite's rigs: tests per rig, what this command selects, hardware and holders."""
    reporter: Any = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is None:
        return
    config = session.config
    items = list(session.items)
    hwi = _session_plugin(config)
    cli = preview_cli(config.getoption("hwi_rigs"))
    selection = select_rigs(cli, os.environ.get("HWI_RIGS"), items)
    reporter.write_line("")
    if not selection.known:
        reporter.write_line("This suite defines no rigs.")
    else:
        for line in _rig_table(config, items, selection):
            reporter.write_line(line)
    reporter.write_line("")
    no_rig = sum(1 for item in items if not item_rigs(item))
    if no_rig:
        reporter.write_line(f"  {_tests(no_rig)} {'needs' if no_rig == 1 else 'need'} no rig.")
    keep, drop = split_by_selection(items, selection.rigs)
    preview = hwi.recorder.preview(keep, selection.rigs, drop, hwi.other_deselected)
    preview[0] = preview[0][:1].upper() + preview[0][1:]
    for line in preview:
        reporter.write_line(f"  {line}")
    if session.testsfailed:
        reporter.write_line("Collection had errors, so this list may be missing rigs.", red=True)


def _uses_xdist(config: pytest.Config) -> bool:
    """Whether the command line asks pytest-xdist to distribute tests (`-n`, `--tx`)."""
    return bool(getattr(config.option, "numprocesses", None) or getattr(config.option, "tx", None))


@pytest.hookimpl(tryfirst=True)
def pytest_runtestloop(session: pytest.Session) -> bool | None:
    """With `--hwi-rigs '?'`, list the suite's rigs instead of running tests, as `--fixtures` does for fixtures.

    With `--hwi-check`, check the rigs the selected tests use instead of running the tests. That runs inside
    `_HwiSession`'s wrapper, which holds the lease; collection errors stop the session as usual.
    """
    hwi = _session_plugin(session.config)
    if hwi.state.listing_rigs:
        if not _is_xdist_worker(session.config):
            _show_rigs(session)
        return True
    if not hwi.state.checking:
        return None
    if session.testsfailed and not session.config.option.continue_on_collection_errors:
        return None
    hwi.run_check(session)
    return True


def _session_plugin(config: pytest.Config) -> _HwiSession:
    """The session's `_HwiSession` plugin."""
    plugin = config.pluginmanager.get_plugin(_SESSION_PLUGIN)
    assert isinstance(plugin, _HwiSession)
    return plugin


def _rig_table(config: pytest.Config, items: list[pytest.Item], selection: RunSelection) -> list[str]:
    """The rows of the `--hwi-rigs '?'` listing: one per known rig, with its hardware and holders under it."""
    registered = registered_rigs()
    known = sorted(selection.known)
    availability = dict(selection.availability)
    wait = config.getoption("hwi_wait")
    for name in known:
        if name not in availability and name in registered:
            availability[name] = registered[name].available()
    problem = probe_rs_problem()
    users = {name: [item for item in items if name in item_rigs(item)] for name in known}
    descriptions = {name: registered[name].description if name in registered else "" for name in known}
    name_w = max(len(name) for name in known)
    desc_w = max(len(d) for d in descriptions.values())
    count_w = max(len(_tests(len(u))) for u in users.values())
    indent = " " * (2 + name_w + 3)
    lines = [f"Rigs this suite knows ({_selection_text(selection)}):", ""]
    for name in known:
        rig = registered.get(name)
        status = selection.why_not(name, problem) or "selected"
        if status == "selected" and availability.get(name) is False:
            status += f", but can't find the bench hardware ({problem})" if problem else ", but not on this machine"
        elif status == "selected" and selection.default and wait and availability.get(name, False) is None:
            status = "selected if detected"
        columns = [f"{name:<{name_w}}"]
        if desc_w:
            columns.append(f"{descriptions[name]:<{desc_w}}")
        columns += [f"{_tests(len(users[name])):>{count_w}}", status]
        lines.append("  " + "   ".join(columns))
        where = rig.where() if rig is not None else None
        if where is None and availability.get(name) is None:
            where = "can't tell from here: --hwi-check runs its detect"
        elif where is None and availability.get(name) is False:
            where = "not on this machine"
        if where:
            lines.append(indent + where)
        holder = _rig_lock_holder(name)
        if holder is not None:
            lines.append(f"{indent}rig lock {held_text(holder)}")
        if config.get_verbosity() > 0:
            lines += [f"{indent}  {item.nodeid}" for item in users[name]]
    return lines


def _selection_text(selection: RunSelection) -> str:
    """What the listing's header says about the selection it previews."""
    if selection.default:
        return "neither --hwi-rigs nor HWI_RIGS is set: every rig this machine has is selected"
    names = ", ".join(sorted(selection.rigs)) or "no rig"
    return f"{selection.source} selects {names}"


def _tests(n: int) -> str:
    return f"{n} test" if n == 1 else f"{n} tests"


def _rig_lock_holder(name: str) -> Holder | None:
    """Who holds rig `name`'s lock right now, if anyone. Takes no lock."""
    try:
        return Locks().holder_of(f"rig/{name}")
    except ValueError:  # a rig name that isn't a valid lock name; leasing it fails the same way
        return None


def pytest_unconfigure(config: pytest.Config) -> None:
    """Forget the rigs this session registered and its bench, so a later in-process session starts clean."""
    clear_registry()
    close_session_bench()


#: Why a rig test fails on a pytest-xdist worker of a run pytest-hwi didn't schedule.
_XDIST_REFUSAL = (
    "pytest-hwi: rig tests only run under pytest-xdist in a run of hwi_paths (`pytest hwtests -n N`), "
    "which pytest-hwi schedules. Run this one without -n"
)
#: The `workerinput` key naming the handoff file of a run pytest-hwi schedules.
_HANDOFF_KEY = "hwi_handoff"


def _is_xdist_worker(config: pytest.Config) -> bool:
    """Whether this session is a pytest-xdist worker."""
    return hasattr(config, "workerinput")


def _handoff_path(config: pytest.Config) -> Path | None:
    """On a worker of a run pytest-hwi schedules, the controller's handoff file; else None."""
    workerinput: dict[str, Any] = getattr(config, "workerinput", {})
    path = workerinput.get(_HANDOFF_KEY)
    return Path(path) if path else None


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session: pytest.Session, config: pytest.Config, items: list[pytest.Item]) -> None:
    """Group the selected tests by rig, after pytest's own selection and reordering.

    A worker of a run pytest-hwi schedules adds the idle test instead, which the scheduler needs. It adds it whatever
    its items are, since the controller decides to schedule before `-k`, `-m` or `--deselect` leave any out.
    """
    if _is_xdist_worker(config):
        if _handoff_path(config) is not None and not config.option.collectonly:
            add_idle_item(session, items)
        return
    if config.getoption("hwi_keep_order"):
        return
    if any(item_rigs(item) for item in items):
        items[:] = order_by_rig(items)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> bool | None:
    """Run the idle test without a report (see `IdleItem`)."""
    return True if isinstance(item, IdleItem) else None


class _HwiSession:
    """Hooks that need per-session state: rig selection, locks and the result file."""

    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.state = config.stash[STATE_KEY]
        #: The run's rig selection, once collection has made it.
        self.selection: RunSelection | None = None
        #: Rigs the run selected.
        self.selected_rigs: frozenset[str] = frozenset()
        #: Tests rig selection deselected.
        self.rig_deselected: list[pytest.Item] = []
        #: Rigs used by tests that rig selection deselected.
        self.rigs_with_deselected_tests: set[str] = set()
        #: Tests deselected by anything other than rig selection.
        self.other_deselected = 0
        #: Rigs deselected by default selection because `available()` said this machine lacks them.
        self.not_here: list[str] = []
        #: Rigs `--hwi-wait` deselected because they weren't detected once leased, with why.
        self.dropped: dict[str, str] = {}
        self._deselecting = False
        self.lease: Lease | None = None
        #: Rigs handed the session's lease, to take it back from when it's released.
        self.leased_rigs: list[Rig[Any]] = []
        self.recorder = Recorder(config)
        #: `--hwi-check`: rigs found busy before leasing, with who holds them.
        self.busy: dict[str, str] = {}
        #: `--hwi-check`: why leasing the free rigs failed, if it did (so nothing was checked).
        self.lease_error: str | None = None
        #: `--hwi-check`: the report, once the check ran.
        self.check_report: list[str] | None = None
        #: `--hwi-check`: how many rigs the run uses aren't ready.
        self.not_ready = 0
        #: Controller of a pytest-xdist run pytest-hwi schedules: it collects, leases, and hands workers the lease.
        self.parallel = False
        #: Whether the collected suite (before selection) has rig tests, so pytest-hwi's scheduler is used.
        self.suite_has_rigs = False
        #: The run's partitions and the tests needing no rig, once the controller has leased.
        self.partitions: list[Partition] = []
        self.no_rig: list[str] = []
        self._handoff_dir: Path | None = None
        #: The controller's session, once it has handed off.
        self._session: pytest.Session | None = None
        #: Worker: whether it has read the controller's handoff, and why that failed if it did.
        self._borrowed = False
        self._borrow_error: str | None = None
        #: Controller: how many workers pytest-xdist starts.
        self._workers = 0

    def pytest_sessionstart(self, session: pytest.Session) -> None:
        """Note the commit and tree state the run starts on, and whether pytest-hwi schedules a pytest-xdist run."""
        if self.state.listing_rigs:
            return
        self.parallel = (
            not _is_xdist_worker(self.config)
            and self.config.pluginmanager.hasplugin("dsession")
            and touches_hwi_paths(self.config)
        )
        self.recorder.scheduled = self.parallel
        if not _is_xdist_worker(self.config):
            self.recorder.session_start()

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node: Any) -> None:
        """Tell each worker of a run pytest-hwi schedules where the controller's handoff will be."""
        if self.parallel:
            if self._handoff_dir is None:
                self._handoff_dir = Path(tempfile.mkdtemp(prefix="pytest-hwi-"))
            node.workerinput[_HANDOFF_KEY] = str(self._handoff_dir / "handoff.json")

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection(self, session: pytest.Session) -> bool | None:
        """Collect in the controller of a run pytest-hwi schedules, or that lists rigs (pytest-xdist's controller
        doesn't otherwise)."""
        if not (self.parallel or (self.state.listing_rigs and not _is_xdist_worker(self.config))):
            return None
        session.perform_collect()
        return True

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_setupnodes(self, config: pytest.Config, specs: list[Any]) -> None:
        """Note how many workers pytest-xdist starts, for the scheduler."""
        self._workers = len(specs)

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_make_scheduler(self, config: pytest.Config, log: Any) -> HwiScheduling | None:
        """Schedule a run of a suite with rig tests: each partition on one worker."""
        if not (self.parallel and self.suite_has_rigs):
            return None
        return HwiScheduling(config, self._workers, self.partitions, self.no_rig, session=self._session)

    def pytest_unconfigure(self, config: pytest.Config) -> None:
        """Remove the handoff file."""
        if self._handoff_dir is not None:
            shutil.rmtree(self._handoff_dir, ignore_errors=True)
            self._handoff_dir = None

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_modifyitems(self, config: pytest.Config, items: list[pytest.Item]) -> None:
        """Select the tests the run's rigs can run, before any other selection.

        Workers of a run pytest-hwi schedules don't select: the controller sends them only what it selected.
        """
        if self.state.listing_rigs or _handoff_path(config) is not None:
            return
        self.suite_has_rigs = any(item_rigs(item) for item in items)
        if self.parallel and self.suite_has_rigs and config.getoption("dist") == "each":
            raise pytest.UsageError("--dist each would run every rig test on every worker: use -n without it")
        selection = select_rigs(config.getoption("hwi_rigs"), os.environ.get("HWI_RIGS"), items)
        self.selection = selection
        self.selected_rigs = selection.rigs
        self.state.default_selection = selection.default
        self.state.availability.update(selection.availability)
        self.not_here = selection.not_here
        keep, drop = split_by_selection(items, self.selected_rigs)
        self.rig_deselected = drop
        for item in drop:
            self.rigs_with_deselected_tests |= item_rigs(item)
        if drop:
            items[:] = keep
            self._deselecting = True
            try:
                config.hook.pytest_deselected(items=drop)
            finally:
                self._deselecting = False

    def pytest_report_collectionfinish(self, config: pytest.Config) -> list[str]:
        """Say which rigs default selection left out because this machine lacks them."""
        if not self.not_here:
            return []
        problem = probe_rs_problem()
        if problem:
            return [f"pytest-hwi: can't find the bench hardware, so deselected: {', '.join(self.not_here)} ({problem})"]
        return [f"pytest-hwi: not on this machine, so deselected: {', '.join(self.not_here)}"]

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        """Count tests deselected by anything other than rig selection."""
        if not self._deselecting:
            self.other_deselected += len(items)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtestloop(self, session: pytest.Session) -> Generator[None, object, object]:
        """Hold the locks of every rig the selected tests use, for the whole test loop.

        In the controller of a run pytest-hwi schedules, also split the tests into partitions and write the
        handoff, before pytest-xdist's loop sends any test.
        """
        collection_failed = session.testsfailed and not session.config.option.continue_on_collection_errors
        if self.parallel and collection_failed:
            n = session.testsfailed
            raise session.Interrupted(f"{n} error{'s' if n != 1 else ''} during collection")
        rigs: set[str] = set()
        listing = self.state.listing_rigs
        if not (session.config.option.collectonly or collection_failed or listing or _is_xdist_worker(self.config)):
            for item in session.items:
                rigs |= item_rigs(item)
        if rigs and self.state.checking:
            self._lock_for_check(session, rigs)
        elif rigs:
            try:
                self._lock(
                    session, rigs, f"pytest-hwi rigs {', '.join(sorted(rigs))}", wait=self.config.option.hwi_wait
                )
            except Busy as e:
                pytest.exit(f"pytest-hwi: {_busy_text(e)}. Pass --hwi-wait to wait for it", returncode=_INTERRUPTED)
            except BenchError as e:
                pytest.exit(f"pytest-hwi: couldn't lease the rigs' hardware: {e}", returncode=_INTERRUPTED)
        try:
            if rigs and self.config.option.hwi_wait and self.state.default_selection:
                rigs -= self._drop_absent(session, rigs)
            if self.parallel:
                self._hand_off(session, rigs)
            return (yield)
        finally:
            self._release()

    def _drop_absent(self, session: pytest.Session, rigs: set[str]) -> set[str]:
        """Bring up each leased rig kept only because `available()` couldn't tell, and deselect the ones that aren't
        detected, releasing the locks only they use. Returns the rigs deselected.

        Default selection keeps such rigs when their hardware is busy (they can't ask it), so a run that waited for
        the hardware would otherwise error every test of a rig the machine turns out not to have.
        """
        leased = {rig.name: rig for rig in self.leased_rigs}
        availability = self.state.availability
        tentative = sorted(name for name in rigs if name in leased and availability.get(name, False) is None)
        for name in tentative:
            reason = try_bring_up(leased[name], self.state)
            if reason is not None:
                self.dropped[name] = reason
        if not self.dropped:
            return set()
        dropped = set(self.dropped)
        self.selected_rigs -= dropped
        keep: list[pytest.Item] = []
        drop: list[pytest.Item] = []
        for item in session.items:
            (drop if item_rigs(item) & dropped else keep).append(item)
        session.items[:] = keep
        self.rig_deselected += drop
        for item in drop:
            self.rigs_with_deselected_tests |= item_rigs(item)
        self._deselecting = True
        try:
            session.config.hook.pytest_deselected(items=drop)
        finally:
            self._deselecting = False

        registered = registered_rigs()
        unavailable = self.state.unavailable

        def locks_of(names: set[str]) -> set[str]:
            return set().union(*(footprint(n, registered.get(n), self.lease, unavailable) for n in names))

        if self.lease is not None:
            self.lease.locks.release(locks_of(dropped) - locks_of(rigs - dropped))
        for rig in [rig for rig in self.leased_rigs if rig.name in dropped]:
            self.leased_rigs.remove(rig)
            rig.leased(None)
        self.state.locked -= dropped
        if not self.state.checking:
            reporter: Any = session.config.pluginmanager.get_plugin("terminalreporter")
            if reporter is not None:
                reasons = "; ".join(f"{name} ({why})" for name, why in sorted(self.dropped.items()))
                reporter.write_line(f"pytest-hwi: not detected once leased, so deselected: {reasons}")
        return dropped

    def _hand_off(self, session: pytest.Session, rigs: set[str]) -> None:
        """Split the selected tests into partitions, write the handoff for the workers, and say how they run."""
        self._session = session
        registered = registered_rigs()
        unavailable = self.state.unavailable
        prints = {name: footprint(name, registered.get(name), self.lease, unavailable) for name in rigs}
        self.partitions, self.no_rig = partition(session.items, prints)
        if self._handoff_dir is not None:
            Handoff(
                locked=sorted(self.state.locked),
                unavailable=dict(unavailable),
                default_selection=self.state.default_selection,
                availability=dict(self.state.availability),
                leased=[rig.name for rig in self.leased_rigs],
                picks=lease_picks(self.leased_rigs, self.lease) if self.lease is not None else {},
            ).write(self._handoff_dir / "handoff.json")
        reporter: Any = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None and self.suite_has_rigs:
            for line in header(self.partitions, session.config.getoption("dist")):
                reporter.write_line(line)

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item: pytest.Item) -> None:
        """On a pytest-xdist worker, use the controller's lease for rig tests, before their rig fixtures run.

        A worker of a run pytest-hwi didn't schedule has no lease to use, so it fails them.
        """
        if not _is_xdist_worker(self.config) or not item_rigs(item):
            return
        path = _handoff_path(self.config)
        if path is None:
            pytest.fail(_XDIST_REFUSAL, pytrace=False)
        self._borrow(path)
        if self._borrow_error is not None:
            pytest.fail(f"pytest-hwi: couldn't use the controller's lease: {self._borrow_error}", pytrace=False)

    def _borrow(self, path: Path) -> None:
        """Read the controller's handoff once: its locks, selection, and picks, which rigs get as a lease of their
        own that holds no lock."""
        if self._borrowed:
            return
        self._borrowed = True
        try:
            handoff = Handoff.read(path)
            registered = registered_rigs()
            picks: dict[Any, Any] = {}
            for name, entries in handoff.picks.items():
                resources = registered[name].resources()
                for index, data in entries:
                    picks[resources[index]] = session_bench().pick_from(data)
        except (OSError, ValueError, KeyError, TypeError, IndexError, BenchError) as e:
            self._borrow_error = f"{type(e).__name__}: {e}"
            return
        self.state.locked |= set(handoff.locked)
        self.state.unavailable.update(handoff.unavailable)
        self.state.default_selection = handoff.default_selection
        self.state.availability.update(handoff.availability)
        self.lease = Lease(Locks(), picks)
        for name in handoff.leased:
            rig = registered[name]
            self.leased_rigs.append(rig)
            rig.leased(self.lease)

    def _lock(self, session: pytest.Session, rigs: set[str], purpose: str, *, wait: bool) -> None:
        """Lease every rig lock (`rig/<name>`) and the rigs' resources, in one pass, and hand rigs the lease.

        Raises `Busy` (or another `BenchError`) if the lease fails.
        """
        root = session.config.rootpath
        worktree = git(root, "rev-parse", "--show-toplevel") or str(root)
        common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        repo = str(Path(common).parent) if common else worktree
        reporter: Any = session.config.pluginmanager.get_plugin("terminalreporter")
        registered = registered_rigs()
        objects = [registered[name] for name in sorted(rigs) if name in registered]

        resources: list[Resource] = [f"rig/{name}" for name in sorted(rigs)]
        wants_bench = False
        for rig in objects:
            extra = rig.resources()
            if not extra:
                continue
            if _rig_available(self.state, rig) is False:
                problem = rig.unavailable_reason() or probe_rs_problem()
                self.state.unavailable[rig.name] = problem or "it isn't on this machine (see `--hwi-rigs '?'`)"
                continue
            resources += extra
            wants_bench = wants_bench or any(not isinstance(r, str) for r in extra)

        def on_wait(what: str, holders: list[tuple[str, Holder | None]]) -> None:
            if reporter is not None:
                reporter.write_line(f"pytest-hwi: waiting for {_wait_text(what, holders)}")

        holder = holder_info(
            project=_session_project(objects, root),
            purpose=purpose,
            repo=repo,
            worktree=worktree,
        )
        if wants_bench:
            self.lease = session_bench().lease(resources, holder, wait=wait, on_wait=on_wait)
        else:
            locks = Locks()
            locks.acquire([r for r in resources if isinstance(r, str)], holder, wait=wait, on_wait=on_wait)
            self.lease = Lease(locks, {})
        self.state.locked |= {name.removeprefix("rig/") for name in self.lease.names if name.startswith("rig/")}
        for rig in objects:
            if rig.name not in self.state.unavailable:
                self.leased_rigs.append(rig)
                rig.leased(self.lease)

    def _lock_for_check(self, session: pytest.Session, rigs: set[str]) -> None:
        """Note the rigs another session holds, then lease the rest in one pass, never waiting.

        A lease that fails anyway (someone took a rig in between) is noted, and the check then checks nothing.
        """
        for name in sorted(rigs):
            blockers = self._blockers(name)
            if blockers:
                self.busy[name] = blockers_text(blockers)
        free = rigs - set(self.busy)
        if not free:
            return
        try:
            self._lock(session, free, f"pytest-hwi check, rigs {', '.join(sorted(free))}", wait=False)
        except Busy as e:
            self.lease_error = _busy_text(e)
        except BenchError as e:
            self.lease_error = f"couldn't lease the rigs' hardware: {e}"

    def _blockers(self, name: str) -> list[tuple[str, Holder | None]]:
        """The held locks that would stop leasing rig `name`: its rig lock and its resources'. Takes no lock."""
        found: list[tuple[str, Holder | None]] = []
        holder = _rig_lock_holder(name)
        if holder is not None:
            found.append((f"rig/{name}", holder))
        rig = registered_rigs().get(name)
        if rig is None or not rig.resources() or _rig_available(self.state, rig) is False:
            return found
        for resource in rig.resources():
            try:
                if isinstance(resource, str):
                    held = Locks().holder_of(resource)
                    if held is not None:
                        found.append((resource, held))
                else:
                    found += session_bench().blockers(resource)
            except (BenchError, ValueError):  # the lease fails on it too, and says why
                pass
        return found

    def run_check(self, session: pytest.Session) -> None:
        """Check each rig the selected tests use, under the session's lease, and write the report."""
        items = list(session.items)
        used = sorted(set().union(*(item_rigs(item) for item in items)))
        registered = registered_rigs()
        leased = {rig.name: rig for rig in self.leased_rigs}
        rows: list[tuple[str, str]] = []
        self.not_ready = 0
        for name in used:
            ready, text = self._check_rig(name, leased.get(name), name in registered)
            if not ready:
                self.not_ready += 1
            rows.append((name, text))
        selection = self.selection
        problem = probe_rs_problem()
        for name in sorted(selection.known - set(used) if selection is not None else ()):
            assert selection is not None
            if name in self.dropped:
                rows.append((name, f"not selected: not detected once leased ({self.dropped[name]})"))
                continue
            why = selection.why_not(name, problem)
            rows.append((name, f"not selected: {why}" if why else "not checked: no selected test uses it"))

        deselected = len(self.rig_deselected) + self.other_deselected
        counts = f"{_tests(len(items))} selected" + (f", {deselected} deselected" if deselected else "")
        report = [f"pytest-hwi: checked the rigs this run uses ({counts}):"]
        width = max((len(name) for name, _ in rows), default=0)
        report += [f"  {name:<{width}}   {text}" for name, text in rows]
        if self.lease_error:
            report.append(f"pytest-hwi: couldn't lease the rigs, so none was checked: {self.lease_error}")
        for line in self.recorder.preview(items, self.selected_rigs, self.rig_deselected, self.other_deselected):
            report.append(line if line.startswith(" ") else f"pytest-hwi: {line}")
        if not used:
            report.append("pytest-hwi: the selected tests use no rig, so there was nothing to check")
        elif self.not_ready:
            report.append(f"pytest-hwi: {self.not_ready} of {len(used)} rigs this run uses aren't ready")
        elif len(used) == 1:
            report.append("pytest-hwi: the rig this run uses is ready")
        else:
            report.append(f"pytest-hwi: all {len(used)} rigs this run uses are ready")
        self.check_report = report

    def _check_rig(self, name: str, rig: Rig[Any] | None, registered: bool) -> tuple[bool, str]:
        """Check one rig the run uses, unless it's busy or wasn't leased: whether it's ready, and its report row."""
        if name in self.busy:
            return False, f"busy: {self.busy[name]}"
        if self.lease_error:
            return False, "not checked"
        if name in self.state.unavailable:
            return False, f"unavailable: {self.state.unavailable[name]}"
        if rig is None:
            return False, "not checked" if registered else "not checked: no rig of that name is registered"
        outcome = check(rig, self.state)
        if not outcome.ready:
            return False, outcome.problem
        details: list[str] = []
        if isinstance(rig, BenchRig):
            details += ready_details(rig, outcome.warned)
        details += [f"warning: {w.message}" for w in outcome.warned if not issubclass(w.category, BenchWarning)]
        return True, f"ready ({', '.join(details)})" if details else "ready"

    def _release(self) -> None:
        """Take the lease back from the rigs and release it."""
        try:
            for rig in self.leased_rigs:
                rig.leased(None)
        finally:
            self.leased_rigs.clear()
            if self.lease is not None:
                self.lease.release()
                self.lease = None
            self.state.locked.clear()

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        """Count collection errors, which make a run incomplete."""
        self.recorder.collect_report(report)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """Record each test's outcome, for the result file."""
        self.recorder.test_report(report)

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        """Write the result file if this was a complete run."""
        if self.state.checking:
            if self.check_report is not None and self.not_ready and session.exitstatus == pytest.ExitCode.OK:
                session.exitstatus = pytest.ExitCode.TESTS_FAILED
            return
        if self.state.listing_rigs:
            if exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED:
                session.exitstatus = pytest.ExitCode.OK  # an empty suite lists as one with no rigs
            return
        if exitstatus in (pytest.ExitCode.USAGE_ERROR, pytest.ExitCode.INTERNAL_ERROR):
            return
        self.recorder.session_finish(
            session, self.selected_rigs, self.rigs_with_deselected_tests, self.other_deselected
        )
        if self.recorder.error is not None:
            session.exitstatus = pytest.ExitCode.INTERNAL_ERROR

    def pytest_terminal_summary(self, terminalreporter: Any) -> None:
        """Report the rig check, or say what was recorded, or why nothing was, or that recording failed."""
        for line in self.check_report or self.recorder.summary:
            terminalreporter.write_line(line)
        if self.check_report is None and self.recorder.error is not None:
            terminalreporter.write_line(self.recorder.error, red=True, bold=True)


_INTERRUPTED = pytest.ExitCode.INTERRUPTED


def _wait_text(what: str, holders: list[tuple[str, Holder | None]]) -> str:
    """What a session is waiting for, and who holds it."""
    if len(holders) == 1 and holders[0][0] == what:
        return f"{lock_text(what)}, in use by {describe_holder(holders[0][1])}"
    details = "; ".join(f"{lock_text(n)} in use by {describe_holder(h)}" for n, h in holders)
    return f"a free {what} ({details})"


def _busy_text(e: Busy) -> str:
    """Why a lease failed, naming the holders."""
    if len(e.holders) == 1 and e.holders[0][0] == e.what:
        return f"{lock_text(e.what)} is in use by {describe_holder(e.holders[0][1])}"
    return str(e)


def _rig_available(state: SessionState, rig: Rig[Any]) -> bool | None:
    """Rig `rig`'s `available()`, from what selection already asked if it did."""
    if rig.name in state.availability:
        return state.availability[rig.name]
    return rig.available()


def _session_project(rigs: list[Rig[Any]], root: Path) -> str | None:
    """The project a session records in its lease: its bench rigs' one project, else the repo's probectl project."""
    projects = {rig.project for rig in rigs if isinstance(rig, BenchRig)}
    if len(projects) == 1:
        return projects.pop()
    return find_project(start=root)
