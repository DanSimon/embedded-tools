"""Running rig tests in parallel under pytest-xdist: partitions of rigs that share no hardware, the handoff that lets
workers use the controller's lease, and the scheduler that gives each partition to one worker."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from probectl import Lease
from pytest_hwi.collection import item_rigs
from pytest_hwi.rig import Rig


@dataclass
class Partition:
    """Rigs no two workers may use at the same time, and the selected tests that use them, in run order."""

    #: The partition's rigs, in the order the run first uses them.
    rigs: list[str]
    #: Node IDs of the tests, in the order they run.
    tests: list[str]

    @property
    def name(self) -> str:
        """How the session header names it: its rigs joined by `+`."""
        return "+".join(self.rigs)


def footprint(name: str, rig: Rig[Any] | None, lease: Lease | None, unavailable: Mapping[str, str]) -> frozenset[str]:
    """The lock names rig `name` uses: its rig lock, its plain lock names, and the port locks of what it leased.

    A rig that isn't registered, or got no lease of its hardware (`unavailable`), only has its rig lock.
    """
    names = {f"rig/{name}"}
    if rig is None or name in unavailable:
        return frozenset(names)
    for resource in rig.resources():
        if isinstance(resource, str):
            names.add(resource)
        elif lease is not None and resource in lease.picks:
            names |= lease.picks[resource].locks
    return frozenset(names)


def partition(
    items: Sequence[pytest.Item], footprints: Mapping[str, frozenset[str]]
) -> tuple[list[Partition], list[str]]:
    """Split `items` into partitions (largest first) and the node IDs of the tests that need no rig.

    Rigs a test uses together, and rigs whose `footprints` share a lock name, are in one partition.
    """
    parent: dict[str, str] = {}

    def find(rig: str) -> str:
        parent.setdefault(rig, rig)
        while parent[rig] != rig:
            parent[rig] = parent[parent[rig]]
            rig = parent[rig]
        return rig

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    order: list[str] = []
    for item in items:
        rigs = sorted(item_rigs(item))
        for rig in rigs:
            if rig not in parent:
                order.append(rig)
            find(rig)
        for other in rigs[1:]:
            union(rigs[0], other)
    owner: dict[str, str] = {}
    for rig in order:
        for lock in sorted(footprints.get(rig, frozenset({f"rig/{rig}"}))):
            if lock in owner:
                union(owner[lock], rig)
            else:
                owner[lock] = rig

    by_root: dict[str, Partition] = {}
    for rig in order:
        by_root.setdefault(find(rig), Partition([], [])).rigs.append(rig)
    no_rig: list[str] = []
    for item in items:
        used = item_rigs(item)
        if used:
            by_root[find(min(used))].tests.append(item.nodeid)
        else:
            no_rig.append(item.nodeid)
    partitions = sorted(by_root.values(), key=lambda p: -len(p.tests))
    return partitions, no_rig


def header(partitions: Sequence[Partition], dist: str) -> list[str]:
    """The session header lines about how the run's rig tests are spread over workers."""
    lines: list[str] = []
    if dist not in ("load", "no"):
        lines.append(f"pytest-hwi: scheduling the tests itself, in place of --dist {dist}")
    if len(partitions) == 1:
        lines.append("pytest-hwi: 1 partition, so rig tests run one at a time")
    elif partitions:
        names = ", ".join(p.name for p in partitions)
        lines.append(f"pytest-hwi: {len(partitions)} partitions run in parallel: {names}")
    return lines


# The handoff: what a worker needs to know about the controller's lease.


@dataclass
class Handoff:
    """The controller's lease and rig selection, as workers use them: written once, before any test is sent."""

    #: Rigs whose locks the controller holds.
    locked: list[str]
    #: Selected rigs that got no lease of their hardware, with why.
    unavailable: dict[str, str]
    #: Whether every rig was selected by default.
    default_selection: bool
    #: Each rig's `available()`, for the rigs selection asked.
    availability: dict[str, bool | None]
    #: Rigs handed the lease.
    leased: list[str]
    #: For each leased rig, its target resources' picks: (index in `resources()`, `Pick.to_dict()`).
    picks: dict[str, list[tuple[int, dict[str, Any]]]]

    def write(self, path: Path) -> None:
        """Write the handoff to `path`, atomically."""
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.__dict__))
        tmp.replace(path)

    @classmethod
    def read(cls, path: Path) -> Handoff:
        """Read a handoff the controller wrote."""
        data = json.loads(path.read_text())
        data["picks"] = {name: [(int(i), pick) for i, pick in picks] for name, picks in data["picks"].items()}
        return cls(**data)


def lease_picks(rigs: Iterable[Rig[Any]], lease: Lease) -> dict[str, list[tuple[int, dict[str, Any]]]]:
    """Each rig's picks in `lease`, by the index of their target in its `resources()`."""
    found: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for rig in rigs:
        picks = [
            (i, lease.picks[r].to_dict())
            for i, r in enumerate(rig.resources())
            if not isinstance(r, str) and r in lease.picks
        ]
        if picks:
            found[rig.name] = picks
    return found


# The scheduler

#: Node ID of the idle test: a no-op every worker of a run pytest-hwi schedules collects last.
IDLE_ID = "::pytest-hwi-idle"


class IdleItem(pytest.Item):
    """The idle test, which a worker runs without a report.

    A pytest-xdist worker only starts a test once it has the next one. The scheduler sends this as the next test
    of a worker that has nothing else of its own to run, so it can start its last test without being given more
    work yet. Once the worker reaches it, it's idle, and the scheduler gives it whatever is left then.
    """

    def runtest(self) -> None:
        """Do nothing."""

    def reportinfo(self) -> tuple[Any, int | None, str]:
        """Where the test is from, for reports (it never has any)."""
        return self.path, None, "pytest-hwi idle"


def add_idle_item(session: pytest.Session, items: list[pytest.Item]) -> None:
    """Append the idle test to a worker's collection."""
    items.append(IdleItem.from_parent(session, name=IDLE_ID.removeprefix("::"), nodeid=IDLE_ID))


class HwiScheduling:
    """An xdist scheduler (its `Scheduling` protocol) that gives each partition to one worker, in order.

    Partitions go out largest first, each to an idle worker, and a worker runs its partition to the end before it
    takes another. A worker is sent at most two tests ahead (the one it runs and the next), so `-x` and
    `--maxfail` stop every worker within a test or two. A worker with nothing left of its own is sent the idle
    test as its next test, so it takes the next partition only once it's idle. Tests needing no rig go to idle
    workers once the partitions have all been taken. Only the tests the controller selected are sent, by node ID,
    so workers needn't select rigs themselves.
    """

    def __init__(
        self,
        config: pytest.Config,
        numnodes: int,
        partitions: Sequence[Partition],
        no_rig: Sequence[str],
        *,
        session: pytest.Session | None = None,
    ):
        self.config = config
        #: The controller's session: its count of collected tests is the tests it selected, which the terminal's
        #: progress goes by (pytest-xdist sets it to a worker's collection, which has more).
        self.session = session
        self.numnodes = numnodes
        #: Partitions not given to a worker yet.
        self.queue: deque[list[str]] = deque(list(p.tests) for p in partitions)
        #: Tests needing no rig not given to a worker yet.
        self.loose: deque[str] = deque(no_rig)
        #: Which partition each rig test is in.
        self.partition_of = {nodeid: n for n, p in enumerate(partitions) for nodeid in p.tests}
        #: Each worker's tests sent and not finished, in order (including the idle test).
        self.pending: dict[Any, list[str]] = {}
        #: Each worker's tests of its partition not sent yet, in order.
        self.held: dict[Any, deque[str]] = {}
        #: Each worker's collection, as node ID -> index, and in order. Kept once a worker is gone, so the initial
        #: collection stays complete.
        self.collections: dict[Any, dict[str, int]] = {}
        self.collection_lists: dict[Any, list[str]] = {}
        self._no_rig = list(no_rig)
        self._wanted = [nodeid for p in partitions for nodeid in p.tests] + list(no_rig) + [IDLE_ID]
        self._started = False

    @property
    def nodes(self) -> list[Any]:
        """The workers taking part."""
        return list(self.pending)

    @property
    def collection_is_completed(self) -> bool:
        """Whether every initial worker has reported its collection."""
        return len(self.collections) >= self.numnodes

    @property
    def tests_finished(self) -> bool:
        """Whether every test was sent, and no worker has more than its last one to run."""
        if not self.collection_is_completed or self._unsent:
            return False
        return all(len(pending) < 2 for pending in self.pending.values())

    @property
    def has_pending(self) -> bool:
        """Whether any test is still to be sent or run."""
        return self._unsent or any(t != IDLE_ID for pending in self.pending.values() for t in pending)

    def add_node(self, node: Any) -> None:
        """Take part a worker that just started."""
        self.pending[node] = []
        self.held[node] = deque()

    def add_node_collection(self, node: Any, collection: Sequence[str]) -> None:
        """Note a worker's collection. One missing a selected test is a collection error: before the first test is
        sent, it stops the run; later (a replacement for a crashed worker), that worker just gets no work."""
        index = {nodeid: i for i, nodeid in enumerate(collection)}
        missing = [nodeid for nodeid in self._wanted if nodeid not in index]
        if missing:
            shown = ", ".join(missing[:3]) + (f" and {len(missing) - 3} more" if len(missing) > 3 else "")
            self._collection_error(f"worker {node.gateway.id} didn't collect tests the controller selected: {shown}")
            if self._started:
                self.pending.pop(node, None)
                self.held.pop(node, None)
                node.shutdown()
                return
            self.queue.clear()
            self.loose.clear()
            self._wanted = []
        self.collections[node] = index
        self.collection_lists[node] = list(collection)
        if self.session is not None:
            self.session.testscollected = len(self.partition_of) + len(self._no_rig)

    def mark_test_complete(self, node: Any, item_index: int, duration: float = 0) -> None:
        """A worker finished a test: send it its next one."""
        self.pending[node].remove(self.collection_lists[node][item_index])
        self._reschedule(node)

    def mark_test_pending(self, item: str) -> None:
        """Run `item` again (a crashed test, for a rerun plugin), with the rest of its partition."""
        self._requeue([item])
        for node in self.nodes:
            self._reschedule(node)

    def remove_pending_tests_from_node(self, node: Any, indices: Sequence[int]) -> None:
        """Not used: this scheduler never steals tests back."""
        raise NotImplementedError

    def remove_node(self, node: Any) -> str | None:
        """Drop a worker that finished or crashed. A crashed one's other unfinished tests are sent elsewhere.

        Returns the test it crashed in, or None.
        """
        pending = self.pending.pop(node, [])
        held = list(self.held.pop(node, ()))
        rest = [t for t in pending[1:] if t != IDLE_ID] + held
        if rest:
            self._requeue(rest)
            for other in self.nodes:
                self._reschedule(other)
        return pending[0] if pending and pending[0] != IDLE_ID else None

    def schedule(self) -> None:
        """Start sending tests, once every worker has collected; later, use workers added since."""
        self._started = True
        for node in self.nodes:
            self._reschedule(node)

    # Internals

    @property
    def _unsent(self) -> bool:
        return bool(self.queue or self.loose or any(self.held.values()))

    def _reschedule(self, node: Any) -> None:
        """Top `node` up to two pending tests (a worker waits for its next test before running its last one), and
        shut it down once there's nothing left to send it."""
        if node.shutting_down or node not in self.pending or node not in self.collections or not self._started:
            return
        pending = self.pending[node]
        while len(pending) < 2:
            nodeid = self._next(node)
            if nodeid is None:
                break
            self._send(node, nodeid)
        if not self.held[node] and not self.queue and not self.loose:
            node.shutdown()

    def _next(self, node: Any) -> str | None:
        """The next test to send `node`, if any: the rest of its partition; when it's idle, the next partition,
        else a test needing no rig; when it's busy and has nothing else, the idle test."""
        held = self.held[node]
        if held:
            return held.popleft()
        busy = [t for t in self.pending[node] if t != IDLE_ID]
        if not busy:
            if self.queue:
                held.extend(self.queue.popleft())
                return held.popleft()
            return self.loose.popleft() if self.loose else None
        if self.loose and not self.queue and busy[-1] not in self.partition_of:
            return self.loose.popleft()
        return IDLE_ID if self.queue or self.loose else None

    def _send(self, node: Any, nodeid: str) -> None:
        self.pending[node].append(nodeid)
        node.send_runtest_some([self.collections[node][nodeid]])

    def _requeue(self, nodeids: Iterable[str]) -> None:
        """Queue tests again, first: rig tests with the rest of their partition (on the worker that has it, if one
        does), others as tests needing no rig."""
        by_partition: dict[int, list[str]] = {}
        loose: list[str] = []
        for nodeid in nodeids:
            if nodeid in self.partition_of:
                by_partition.setdefault(self.partition_of[nodeid], []).append(nodeid)
            else:
                loose.append(nodeid)
        for n, tests in by_partition.items():
            holder = next(
                (
                    node
                    for node in self.nodes
                    if not node.shutting_down
                    and any(self.partition_of.get(t) == n for t in [*self.pending[node], *self.held[node]])
                ),
                None,
            )
            queued = next((unit for unit in self.queue if self.partition_of.get(unit[0]) == n), None)
            if holder is not None:
                self.held[holder].extendleft(reversed(tests))
            elif queued is not None:
                queued[:0] = tests
            else:
                self.queue.appendleft(tests)
        self.loose.extendleft(reversed(loose))

    def _collection_error(self, message: str) -> None:
        report = pytest.CollectReport("pytest-hwi", "failed", longrepr=f"pytest-hwi: {message}", result=[])
        self.config.hook.pytest_collectreport(report=report)
