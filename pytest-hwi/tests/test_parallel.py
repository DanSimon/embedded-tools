"""Tests for running under pytest-xdist: partitions, the scheduler, workers using the controller's lease, complete
runs, and the refusal for runs pytest-hwi doesn't schedule."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from probectl import Bench as Inventory
from probectl import Locks
from pytest_hwi.parallel import IDLE_ID, HwiScheduling, Partition

from .conftest import Bench, World, git_commit_all, init_repo

pytest.importorskip("xdist")

#: Added to a suite's conftest: `span(name)` logs when a test starts and ends, and in which process.
SPAN = """
import os
import time


def span(name, seconds=0.4):
    log("start", name, str(os.getpid()), repr(time.time()))
    time.sleep(seconds)
    log("end", name, str(os.getpid()), repr(time.time()))
"""


def spans(bench: Bench) -> dict[str, dict[str, Any]]:
    """Each test's span from the event log: its worker's pid, start and end."""
    found: dict[str, dict[str, Any]] = {}
    for line in bench.events(subdir="hwtests"):
        what, *rest = line.split()
        if what in ("start", "end"):
            name, pid, at = rest
            found.setdefault(name, {})["pid"] = int(pid)
            found[name][what] = float(at)
    return found


def suite(bench: Bench, rigs: str, tests: str, *connect: str) -> None:
    """Write a suite in `hwtests/`: the fake rigs, `span`, `rigs`, and `tests` (which can use `span`)."""
    bench.conftest(SPAN + rigs, subdir="hwtests")
    (bench.path / "hwtests" / "test_hw.py").write_text("from conftest import span\n\n" + tests)
    bench.connect(*connect, subdir="hwtests")


def run(bench: Bench, *args: str, n: int = 2) -> pytest.RunResult:
    return bench.pytester.runpytest("-n", str(n), "hwtests", *args)


def test_independent_rigs_run_at_the_same_time(bench: Bench) -> None:
    suite(
        bench,
        "a = rig_fixture(FileRig('a'))\nb = rig_fixture(FileRig('b'))\n",
        "def test_a(a):\n    span('a')\n\ndef test_b(b):\n    span('b')\n",
        "a",
        "b",
    )
    result = run(bench)
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(["pytest-hwi: 2 partitions run in parallel: a, b"])
    s = spans(bench)
    assert s["a"]["pid"] != s["b"]["pid"]
    assert s["a"]["start"] < s["b"]["end"] and s["b"]["start"] < s["a"]["end"]
    assert Locks().status() == []


def test_a_test_using_two_rigs_keeps_them_on_one_worker(bench: Bench) -> None:
    suite(
        bench,
        "a = rig_fixture(FileRig('a'))\nb = rig_fixture(FileRig('b'))\nc = rig_fixture(FileRig('c'))\n",
        "def test_a(a):\n    span('a', 0.1)\n\n"
        "def test_ab(a, b):\n    span('ab', 0.1)\n\n"
        "def test_b(b):\n    span('b', 0.1)\n\n"
        "def test_c(c):\n    span('c', 0.1)\n",
        "a",
        "b",
        "c",
    )
    result = run(bench, n=3)
    result.assert_outcomes(passed=4)
    result.stdout.fnmatch_lines(["pytest-hwi: 2 partitions run in parallel: a+b, c"])
    s = spans(bench)
    assert s["a"]["pid"] == s["ab"]["pid"] == s["b"]["pid"]
    assert s["a"]["end"] <= s["ab"]["start"] and s["ab"]["end"] <= s["b"]["start"]


def test_plain_rigs_sharing_a_lock_name_share_a_partition(bench: Bench) -> None:
    rigs = """
class Relay(FileRig):
    def resources(self):
        return ["relay/bench1"]

a = rig_fixture(Relay('a'))
b = rig_fixture(Relay('b'))
c = rig_fixture(FileRig('c'))
"""
    suite(
        bench,
        rigs,
        "def test_a(a):\n    span('a', 0.1)\n\ndef test_b(b):\n    span('b', 0.1)\n\ndef test_c(c):\n    span('c', 0.1)\n",
        "a",
        "b",
        "c",
    )
    result = run(bench)
    result.assert_outcomes(passed=3)
    result.stdout.fnmatch_lines(["pytest-hwi: 2 partitions run in parallel: a+b, c"])
    s = spans(bench)
    assert s["a"]["pid"] == s["b"]["pid"]


def test_one_partition_says_so(bench: Bench) -> None:
    suite(bench, "a = rig_fixture(FileRig('a'))\n", "def test_a(a):\n    pass\n\ndef test_plain():\n    pass\n", "a")
    result = run(bench)
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(["pytest-hwi: 1 partition, so rig tests run one at a time"])


def test_no_rig_tests_fill_in_on_other_workers(bench: Bench) -> None:
    plain = "".join(f"def test_plain{n}():\n    span('plain{n}', 0.05)\n\n" for n in range(6))
    rig = "".join(f"def test_a{n}(a):\n    span('a{n}', 0.2)\n\n" for n in range(3))
    suite(bench, "a = rig_fixture(FileRig('a'))\n", rig + plain, "a")
    run(bench).assert_outcomes(passed=9)
    s = spans(bench)
    rig_pids = {s[f"a{n}"]["pid"] for n in range(3)}
    assert len(rig_pids) == 1
    assert {s[f"plain{n}"]["pid"] for n in range(6)} - rig_pids


def test_rig_selection_sends_only_selected_tests(bench: Bench) -> None:
    suite(
        bench,
        "a = rig_fixture(FileRig('a'))\nb = rig_fixture(FileRig('b'))\n",
        "def test_a(a):\n    span('a', 0)\n\ndef test_b(b):\n    span('b', 0)\n\ndef test_plain():\n    pass\n",
        "a",
        "b",
    )
    result = run(bench, "--hwi-rigs", "a")
    result.assert_outcomes(passed=2, deselected=1)
    assert set(spans(bench)) == {"a"}


def test_busy_rig_stops_the_run_before_any_test(bench: Bench) -> None:
    suite(
        bench,
        "a = rig_fixture(FileRig('a'))\n",
        "def test_a(a):\n    span('a', 0)\n\ndef test_plain():\n    pass\n",
        "a",
    )
    other = Locks()
    other.acquire(["rig/a"], {"pid": 4242, "host": "bench"})
    try:
        result = run(bench)
    finally:
        other.release()
    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.fnmatch_lines(["*rig a is in use by pid 4242 on bench*--hwi-wait*"])
    assert bench.events(subdir="hwtests") == []


def test_wait_for_a_busy_rig(bench: Bench) -> None:
    suite(bench, "a = rig_fixture(FileRig('a'))\n", "def test_a(a):\n    span('a', 0)\n", "a")
    other = Locks()
    other.acquire(["rig/a"], {"pid": 4242, "host": "bench"})
    threading.Timer(0.5, other.release).start()
    result = run(bench, "--hwi-wait")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["*waiting for rig a, in use by pid 4242*"])


def test_crashed_worker_s_partition_runs_on_another_worker(bench: Bench) -> None:
    tests = (
        "import os\n\n"
        "def test_a1(a):\n    span('a1', 0)\n    os._exit(1)\n\n"
        "def test_a2(a):\n    span('a2', 0)\n\n"
        "def test_a3(a):\n    span('a3', 0)\n\n"
        "def test_plain():\n    pass\n"
    )
    suite(bench, "a = rig_fixture(FileRig('a'))\n", tests, "a")
    result = run(bench)
    result.assert_outcomes(passed=3, failed=1)
    result.stdout.fnmatch_lines(["*replacing crashed worker*"])
    s = spans(bench)
    assert s["a2"]["pid"] == s["a3"]["pid"] != s["a1"]["pid"]


def test_dist_each_is_a_usage_error(bench: Bench) -> None:
    suite(bench, "a = rig_fixture(FileRig('a'))\n", "def test_a(a):\n    pass\n", "a")
    result = run(bench, "--dist", "each")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*--dist each would run every rig test on every worker*"])


def test_other_dist_modes_are_replaced(bench: Bench) -> None:
    suite(bench, "a = rig_fixture(FileRig('a'))\n", "def test_a(a):\n    pass\n", "a")
    result = run(bench, "--dist", "loadfile")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["pytest-hwi: scheduling the tests itself, in place of --dist loadfile"])


def test_collection_errors_stop_the_run(bench: Bench) -> None:
    suite(bench, "a = rig_fixture(FileRig('a'))\n", "def test_a(a):\n    span('a', 0)\n", "a")
    (bench.path / "hwtests" / "test_bad.py").write_text("def broken(:\n")
    result = run(bench)
    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.fnmatch_lines(["*Interrupted: 1 error during collection*"])
    assert spans(bench) == {}


def test_parallel_complete_run_records_like_a_serial_one(
    bench: Bench, tmp_path_factory: pytest.TempPathFactory
) -> None:
    out = tmp_path_factory.mktemp("out")
    init_repo(bench.path)
    (bench.path / "pyproject.toml").write_text(f'[tool.pytest.ini_options]\nhwi_results = "{out}/r.json"\n')
    suite(
        bench,
        "board = rig_fixture(FileRig('a'), FileRig('b'))\nprobe = rig_fixture(FileRig('p'))\n",
        "def test_plain():\n    pass\n\ndef test_board(board):\n    pass\n\n"
        "def test_probe(probe):\n    pass\n\ndef test_both(board, probe):\n    assert board != 'value-b'\n",
        "a",
        "b",
        "p",
    )
    git_commit_all(bench.path)
    documents = []
    for args in ([], ["-n", "3"]):
        result = bench.pytester.runpytest("hwtests", *args)
        result.assert_outcomes(passed=5, failed=1)
        result.stdout.fnmatch_lines(["pytest-hwi: recorded *"])
        doc = json.loads((out / "r.json").read_text())
        for group in (doc, doc["no_rig"], *doc["rigs"].values()):
            del group["finished"]
        documents.append(doc)
        (out / "r.json").unlink()
    assert documents[0] == documents[1]


def test_unit_tests_outside_hwi_paths_are_left_alone(bench: Bench) -> None:
    bench.conftest("board = rig_fixture(FileRig('a'))\n")
    bench.pytester.makepyfile("def test_one():\n    pass\n\ndef test_two():\n    pass\n")
    result = bench.pytester.runpytest("-n", "2")
    result.assert_outcomes(passed=2)
    result.stdout.no_fnmatch_line("*pytest-hwi*")
    result.stdout.no_fnmatch_line("collected *")


def test_rig_tests_outside_hwi_paths_are_refused(bench: Bench) -> None:
    (bench.path / "hwtests").mkdir()
    bench.conftest("board = rig_fixture(FileRig('a'))\n", subdir="other")
    (bench.path / "other" / "test_hw.py").write_text("def test_x(board):\n    pass\n\ndef test_plain():\n    pass\n")
    bench.connect("a", subdir="other")
    result = bench.pytester.runpytest("-n", "2", "other")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(
        ["*rig tests only run under pytest-xdist in a run of hwi_paths*Run this one without -n*"]
    )
    result.stdout.no_fnmatch_line("*INTERNALERROR*")
    assert bench.events(subdir="other") == []


# Bench rigs: the partitions follow the hardware the lease got, and workers use the controller's picks.

BENCH_RIGS = """
from pytest_hwi.bench import BenchRig


class Board(BenchRig):
    def detect(self):
        return True

    def open(self):
        return self


n1 = rig_fixture(Board("n1", project="acme", profile="nrf54l15"))
n2 = rig_fixture(Board("n2", project="acme", profile="nrf54l15"))
dut = rig_fixture(Board("dut", project="esp32-swd", probe_profile="dut"))
other = rig_fixture(Board("other", project="acme", profile="nrf52833"))
"""

BENCH_TESTS = """
from probectl import Locks

def test_n1(n1):
    assert (n1.board.name, n1.port, n1.selector) == ("dk54-a", "swd4.1", "1209:0001-1:SER1")
    held = dict(Locks().status())
    assert held["port/swd4.1"]["pid"] != os.getpid()
    span("n1", 0.3)

def test_n2(n2):
    assert n2.board.name == "dk54-a"
    span("n2", 0.3)

def test_dut(dut):
    assert dut.port is None and {n: b.name for n, b in dut.boards.items()} == {1: "dk54-a"}
    span("dut", 0.3)

def test_other(other):
    assert (other.board.name, other.selector) == ("dk52-a", "1209:0001-0:SER2")
    span("other", 0.3)
"""


@pytest.fixture
def inventory(world: World) -> Iterator[Inventory]:
    """Two probes on USB: swd4 (esp32-swd's `dut`) with dk54-a on port 1, and swd5 with dk52-a on port 0."""
    world.probe("SER1", [0, 1, 2, 3])
    world.probe("SER2", [0, 1])
    bench = Inventory.open()
    bench.inventory.add_probe("swd4", "1209:0001:SER1", ports=4, profiles={"esp32-swd": "dut"})
    bench.inventory.add_probe("swd5", "1209:0001:SER2", ports=2)
    bench.add_board("dk54-a", "nRF54L15", at=("swd4", 1), profiles={"acme": "nrf54l15"})
    bench.add_board("dk52-a", "nRF52833_xxAA", at=("swd5", 0), profiles={"acme": "nrf52833"})
    yield bench
    bench.close()


def test_bench_rigs_sharing_hardware_share_a_partition(bench: Bench, inventory: Inventory) -> None:
    """Two rigs with one label share its board; a probe rig shares its probe with the board rig on it."""
    bench.conftest(SPAN + BENCH_RIGS, subdir="hwtests")
    (bench.path / "hwtests" / "test_hw.py").write_text("import os\nfrom conftest import span\n" + BENCH_TESTS)
    result = run(bench, n=3)
    result.assert_outcomes(passed=4)
    result.stdout.fnmatch_lines(["pytest-hwi: 2 partitions run in parallel: n1+n2+dut, other"])
    s = spans(bench)
    assert s["n1"]["pid"] == s["n2"]["pid"] == s["dut"]["pid"] != s["other"]["pid"]
    assert s["other"]["start"] < s["n1"]["end"]
    assert Locks().status() == []


def test_unavailable_bench_rig_fails_on_the_worker(bench: Bench, inventory: Inventory) -> None:
    inventory.unplace("dk52-a")
    bench.conftest(SPAN + BENCH_RIGS, subdir="hwtests")
    (bench.path / "hwtests" / "test_hw.py").write_text("import os\nfrom conftest import span\n" + BENCH_TESTS)
    result = run(bench, "--hwi-rigs", "n1,other")
    result.assert_outcomes(passed=1, errors=1, deselected=2)
    result.stdout.fnmatch_lines(["*RigUnavailable: rig other's hardware wasn't leased*"])


def test_exitfirst_stops_every_worker(bench: Bench) -> None:
    tests = "def test_a(a):\n    assert False\n\n" + "".join(
        f"def test_b{i}(b):\n    span('b{i}', 0.3)\n\n" for i in range(8)
    )
    suite(bench, "a = rig_fixture(FileRig('a'))\nb = rig_fixture(FileRig('b'))\n", tests, "a", "b")
    result = run(bench, "-x")
    outcomes = result.parseoutcomes()
    assert outcomes["failed"] == 1
    assert outcomes.get("passed", 0) <= 3


def test_an_idle_worker_takes_the_next_partition(bench: Bench) -> None:
    suite(
        bench,
        "a = rig_fixture(FileRig('a'))\nb = rig_fixture(FileRig('b'))\nc = rig_fixture(FileRig('c'))\n",
        "def test_a(a):\n    span('a', 1.5)\n\ndef test_b(b):\n    span('b', 0.1)\n\n"
        "def test_c(c):\n    span('c', 0.1)\n",
        "a",
        "b",
        "c",
    )
    result = run(bench, "-v")
    result.assert_outcomes(passed=3)
    result.stdout.fnmatch_lines(["*[[]100%[]]*"])  # the idle test isn't counted
    result.stdout.no_fnmatch_line("*pytest-hwi-idle*")
    s = spans(bench)
    assert s["c"]["pid"] == s["b"]["pid"] != s["a"]["pid"]
    assert s["c"]["end"] < s["a"]["end"]


@pytest.mark.parametrize("args", [["-k", "plain"], ["-m", "not hw"], ["--deselect", "hwtests/test_hw.py::test_a"]])
def test_selection_leaving_out_every_rig_test(bench: Bench, args: list[str]) -> None:
    tests = (
        "import pytest\n\n@pytest.mark.hw\ndef test_a(a):\n    span('a', 0.1)\n\n"
        "@pytest.mark.hw\ndef test_b(b):\n    span('b', 0.1)\n\ndef test_plain():\n    span('plain', 0.1)\n"
    )
    rigs = "a = rig_fixture(FileRig('a'))\nb = rig_fixture(FileRig('b'))\n"
    marker = "\n\ndef pytest_configure(config):\n    config.addinivalue_line('markers', 'hw: uses a rig')\n"
    suite(bench, rigs + marker, tests, "a", "b")
    if args[0] == "--deselect":
        args = [*args, "--deselect", "hwtests/test_hw.py::test_b"]
    result = run(bench, *args)
    result.assert_outcomes(passed=1, deselected=2)
    assert "plain" in spans(bench)
    assert Locks().status() == []


def test_selection_leaving_out_every_test(bench: Bench) -> None:
    suite(bench, "a = rig_fixture(FileRig('a'))\n", "def test_a(a):\n    span('a', 0.1)\n", "a")
    result = run(bench, "-k", "nothing")
    result.assert_outcomes(deselected=1)
    assert result.ret == pytest.ExitCode.NO_TESTS_COLLECTED
    assert Locks().status() == []


# The scheduler on its own, with fake workers.


class FakeNode:
    """A worker as the scheduler sees it: what it was sent, and whether it was told to shut down."""

    def __init__(self, name: str) -> None:
        self.gateway = type("Gateway", (), {"id": name})()
        self.sent: list[int] = []
        self.shutting_down = False

    def send_runtest_some(self, indices: list[int]) -> None:
        self.sent.extend(indices)

    def shutdown(self) -> None:
        self.shutting_down = True

    def __repr__(self) -> str:
        return f"<FakeNode {self.gateway.id}>"


class FakeConfig:
    """Just enough of a config for the scheduler: it reports collection errors through the hook."""

    def __init__(self) -> None:
        self.errors: list[str] = []
        self.hook = self

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        self.errors.append(str(report.longrepr))


COLLECTION = ["t::a1", "t::a2", "t::a3", "t::b1", "t::c1", "t::p1", "t::p2", "t::p3", "t::x", IDLE_ID]
IDLE = IDLE_ID


def scheduler(
    nodes: list[FakeNode], partitions: list[Partition] | None = None, no_rig: list[str] | None = None
) -> HwiScheduling:
    """A scheduler with `nodes` collected: by default for partitions a (3 tests) and b (1), and 3 tests needing
    no rig."""
    if partitions is None:
        partitions = [Partition(["a"], ["t::a1", "t::a2", "t::a3"]), Partition(["b"], ["t::b1"])]
    if no_rig is None:
        no_rig = ["t::p1", "t::p2", "t::p3"]
    sched = HwiScheduling(FakeConfig(), len(nodes), partitions, no_rig)  # type: ignore[arg-type]
    for node in nodes:
        sched.add_node(node)
        sched.add_node_collection(node, COLLECTION)
    sched.schedule()
    return sched


def sent(node: FakeNode) -> list[str]:
    return [COLLECTION[i] for i in node.sent]


def finish(sched: HwiScheduling, node: FakeNode, nodeid: str) -> None:
    sched.mark_test_complete(node, COLLECTION.index(nodeid))


def test_scheduler_gives_each_partition_to_one_worker() -> None:
    one, two = FakeNode("gw0"), FakeNode("gw1")
    sched = scheduler([one, two])
    assert sent(one) == ["t::a1", "t::a2"]
    assert sent(two) == ["t::b1", IDLE]
    finish(sched, one, "t::a1")
    assert sent(one) == ["t::a1", "t::a2", "t::a3"]
    finish(sched, one, "t::a2")
    assert sent(one)[3:] == [IDLE]
    finish(sched, two, "t::b1")
    assert sent(two)[2:] == ["t::p1"]
    finish(sched, two, IDLE)
    assert sent(two)[3:] == ["t::p2"]
    finish(sched, one, "t::a3")
    assert sent(one)[4:] == ["t::p3"]
    assert one.shutting_down and not two.shutting_down
    finish(sched, two, "t::p1")
    assert two.shutting_down
    assert "t::x" not in sent(one) + sent(two)
    assert not sched.tests_finished
    finish(sched, one, IDLE)
    assert sched.tests_finished


def test_scheduler_sends_at_most_two_tests_ahead() -> None:
    """So that when `-x` shuts every worker down, none has a partition's worth of tests still to run."""
    one, two = FakeNode("gw0"), FakeNode("gw1")
    sched = scheduler([one, two])
    for nodeid in ("t::a1", "t::a2"):
        assert len(sched.pending[one]) == 2
        finish(sched, one, nodeid)
    assert sched.pending[one] == ["t::a3", IDLE]


def test_scheduler_gives_the_next_partition_to_the_first_idle_worker() -> None:
    one, two = FakeNode("gw0"), FakeNode("gw1")
    partitions = [Partition([r], [f"t::{r}1"]) for r in "abc"]
    sched = scheduler([one, two], partitions, [])
    assert sent(one) == ["t::a1", IDLE] and sent(two) == ["t::b1", IDLE]
    finish(sched, two, "t::b1")
    assert sent(two)[2:] == ["t::c1"]
    assert sent(one) == ["t::a1", IDLE]


def test_scheduler_keeps_tests_needing_no_rig_for_idle_workers() -> None:
    one, two = FakeNode("gw0"), FakeNode("gw1")
    sched = scheduler([one, two], [Partition(["a"], ["t::a1"])], ["t::p1", "t::p2"])
    assert sent(one) == ["t::a1", IDLE]
    assert sent(two) == ["t::p1", "t::p2"]
    finish(sched, two, "t::p1")
    assert two.shutting_down and not one.shutting_down


def test_scheduler_reruns_a_crashed_worker_s_partition_elsewhere() -> None:
    one, two = FakeNode("gw0"), FakeNode("gw1")
    sched = scheduler([one, two])
    finish(sched, one, "t::a1")
    assert sched.remove_node(one) == "t::a2"
    assert sent(two) == ["t::b1", IDLE]
    finish(sched, two, "t::b1")
    assert sent(two)[2:] == ["t::a3"]


def test_scheduler_stops_if_a_worker_collected_other_tests() -> None:
    config = FakeConfig()
    one, two = FakeNode("gw0"), FakeNode("gw1")
    partitions = [Partition(["a"], ["t::a1"])]
    sched = HwiScheduling(config, 2, partitions, [])  # type: ignore[arg-type]
    for node, collection in ((one, ["t::a1", IDLE]), (two, ["t::other", IDLE])):
        sched.add_node(node)
        sched.add_node_collection(node, collection)
    sched.schedule()
    assert config.errors == ["pytest-hwi: worker gw1 didn't collect tests the controller selected: t::a1"]
    assert one.sent == two.sent == []
    assert one.shutting_down and two.shutting_down and sched.tests_finished


def test_footprints_join_rigs(tmp_path: Path) -> None:
    """Rigs whose footprints share a lock name are one partition, even when no test uses them together."""
    from pytest_hwi.parallel import partition

    class Item:
        def __init__(self, nodeid: str, rigs: set[str]) -> None:
            from pytest_hwi.collection import RIGSET_KEY

            self.nodeid = nodeid
            self.stash = pytest.Stash()
            self.stash[RIGSET_KEY] = frozenset(rigs)

    items = [Item("t::a", {"a"}), Item("t::b", {"b"}), Item("t::c", {"c"}), Item("t::x", set())]
    prints = {
        "a": frozenset({"rig/a", "port/swd4.1"}),
        "b": frozenset({"rig/b", "port/swd4.1"}),
        "c": frozenset({"rig/c"}),
    }
    parts, no_rig = partition(items, prints)  # type: ignore[arg-type]
    assert [(p.name, p.tests) for p in parts] == [("a+b", ["t::a", "t::b"]), ("c", ["t::c"])]
    assert no_rig == ["t::x"]
