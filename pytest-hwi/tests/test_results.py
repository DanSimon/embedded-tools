"""Tests for recording runs: the completeness rules, status groups, merging into the result file, narrowed runs."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from pytest_hwi.results import KEEP_NARROWED, Group, add_narrowed, build_groups, upgrade, write_atomic

from .conftest import Bench, git_commit_all, init_repo, run_git

RIGS = "board = rig_fixture(FileRig('a'), FileRig('b'))\nprobe = rig_fixture(FileRig('p'))\n"

TESTS = """
def test_plain():
    pass

def test_board(board):
    pass

def test_probe(probe):
    pass

def test_both(board, probe):
    pass
"""


class Repo:
    """A bench project in a git repo, with its hardware tests in `hwtests/` and results kept outside it."""

    def __init__(self, bench: Bench, out: Path) -> None:
        self.bench = bench
        self.pytester = bench.pytester
        self.path = bench.path
        self.out = out

    def configure(self, extra: str = "") -> None:
        """Write the pyproject, pointing the result file outside the repo."""
        (self.path / "pyproject.toml").write_text(
            f'[tool.pytest.ini_options]\nhwi_results = "{self.out}/r-{{commit}}.json"\n{extra}'
        )

    def commit(self) -> str:
        """Commit everything, returning the commit hash."""
        return git_commit_all(self.path)

    def run(self, *args: str) -> pytest.RunResult:
        """Run pytest in the repo."""
        return self.pytester.runpytest(*args)

    def result_path(self, commit: str) -> Path:
        """The result file for `commit`."""
        return self.out / f"r-{commit}.json"

    def result(self, commit: str) -> dict[str, Any] | None:
        """Return the result file for `commit`, or None if there isn't one."""
        path = self.result_path(commit)
        return json.loads(path.read_text()) if path.exists() else None

    def complete(self, commit: str) -> dict[str, Any] | None:
        """Return the result file for `commit` if it records a complete run, else None."""
        doc = self.result(commit)
        return doc if doc is not None and "rigs" in doc else None

    def edit(self, commit: str, **changes: Any) -> None:
        """Rewrite the result file with top-level `changes`, keeping its mode."""
        doc = self.result(commit)
        assert doc is not None
        doc.update(changes)
        self.result_path(commit).write_text(json.dumps(doc))


@pytest.fixture
def repo(bench: Bench, tmp_path_factory: pytest.TempPathFactory) -> Repo:
    """A committed, clean repo with the four-test suite and every rig connected."""
    r = Repo(bench, tmp_path_factory.mktemp("out"))
    init_repo(r.path)
    r.configure()
    bench.conftest(RIGS, subdir="hwtests")
    (r.path / "hwtests" / "test_hw.py").write_text(TESTS)
    bench.connect("a", "b", "p", subdir="hwtests")
    r.commit()
    return r


def head(repo: Repo) -> str:
    return run_git(repo.path, "rev-parse", "HEAD")


def counts(group: dict[str, Any]) -> dict[str, Any]:
    """A group without when and where it was recorded."""
    return {key: value for key, value in group.items() if key not in ("finished", "host")}


def test_complete_run_records_every_group(repo: Repo) -> None:
    result = repo.run("hwtests")
    result.assert_outcomes(passed=6)
    doc = repo.result(head(repo))
    assert doc is not None
    assert doc["format"] == 2
    assert doc["commit"] == head(repo)
    assert doc["selected_rigs"] == ["a", "b", "p"]
    assert counts(doc["no_rig"]) == {"outcome": "passed", "passed": 1, "failed": 0, "skipped": 0, "failures": []}
    assert {name: g["passed"] for name, g in doc["rigs"].items()} == {"a": 2, "b": 2, "p": 3}
    for group in (doc["no_rig"], *doc["rigs"].values()):
        assert (group["finished"], group["host"]) == (doc["finished"], doc["host"])
    assert "narrowed" not in doc
    result.stdout.fnmatch_lines(["pytest-hwi: recorded * (hwi passed, hwi/a passed, hwi/b passed, hwi/p passed) in *"])


def test_rig_selection_records_only_fully_selected_rigs(repo: Repo) -> None:
    result = repo.run("hwtests", "--hwi-rigs", "a,p")
    result.assert_outcomes(passed=4, deselected=2)
    doc = repo.result(head(repo))
    assert doc is not None
    assert doc["selected_rigs"] == ["a", "p"]
    # test_both[b] needs p too, so p isn't fully covered by this run.
    assert list(doc["rigs"]) == ["a"]
    assert doc["no_rig"]["passed"] == 1
    result.stdout.fnmatch_lines(["pytest-hwi: hwi/p not recorded: tests using p need rigs not selected"])


def test_none_records_only_no_rig_group(repo: Repo) -> None:
    repo.run("hwtests", "--hwi-rigs", "none").assert_outcomes(passed=1, deselected=5)
    doc = repo.result(head(repo))
    assert doc is not None
    assert doc["no_rig"]["passed"] == 1
    assert doc["rigs"] == {}


def test_rig_only_suite_still_records_no_rig_group(repo: Repo) -> None:
    (repo.path / "hwtests" / "test_hw.py").write_text("def test_board(board):\n    pass\n")
    repo.commit()
    result = repo.run("hwtests")
    result.assert_outcomes(passed=2)
    doc = repo.result(head(repo))
    assert doc is not None
    assert counts(doc["no_rig"]) == {"outcome": "passed", "passed": 0, "failed": 0, "skipped": 0, "failures": []}
    result.stdout.fnmatch_lines(["pytest-hwi: recorded * (hwi passed, hwi/a passed, hwi/b passed) in *"])


def test_failures_and_skips_are_recorded(repo: Repo) -> None:
    (repo.path / "hwtests" / "test_more.py").write_text(
        "import pytest\n\n"
        "def test_bad(board):\n    assert board != 'value-b'\n\n"
        "def test_skip():\n    pytest.skip('no')\n"
    )
    (repo.path / "hwtests" / "p.present").unlink()  # p's tests error
    repo.commit()
    repo.run("hwtests")
    doc = repo.result(head(repo))
    assert doc is not None
    assert counts(doc["no_rig"]) == {"outcome": "passed", "passed": 1, "failed": 0, "skipped": 1, "failures": []}
    assert doc["rigs"]["a"]["outcome"] == "failed"  # test_both[a] errors: p is missing
    assert sorted(doc["rigs"]["b"]["failures"]) == [
        "hwtests/test_hw.py::test_both[b]",
        "hwtests/test_more.py::test_bad[b]",
    ]
    p = doc["rigs"]["p"]
    assert (p["outcome"], p["passed"], p["failed"], p["skipped"]) == ("failed", 0, 3, 0)
    assert sorted(p["failures"]) == [
        "hwtests/test_hw.py::test_both[a]",
        "hwtests/test_hw.py::test_both[b]",
        "hwtests/test_hw.py::test_probe",
    ]


def test_testpaths_run_counts(repo: Repo) -> None:
    repo.configure('testpaths = ["hwtests"]\n')
    repo.commit()
    repo.run()
    assert repo.result(head(repo)) is not None


def test_hwi_paths_option(repo: Repo) -> None:
    (repo.path / "more").mkdir()
    (repo.path / "more" / "test_m.py").write_text("def test_m():\n    pass\n")
    repo.configure('hwi_paths = ["hwtests", "more"]\n')
    repo.commit()
    repo.run("hwtests").stdout.fnmatch_lines(["*the run's paths (hwtests) aren't exactly hwi_paths (hwtests, more)"])
    repo.run("more", "hwtests/")
    doc = repo.result(head(repo))
    assert doc is not None
    assert doc["no_rig"]["passed"] == 2


@pytest.mark.parametrize(
    ("args", "reason", "rigs"),
    [
        (["hwtests/test_hw.py"], "the run's paths (hwtests/test_hw.py) aren't exactly hwi_paths (hwtests)", "abp"),
        (["hwtests/test_hw.py::test_plain"], "the run named individual tests (`::`)", ""),
        (["hwtests", "-k", "plain"], "5 test(s) deselected by -k, -m, --deselect or similar", ""),
        (["hwtests", "--deselect", "hwtests/test_hw.py::test_plain"], "1 test(s) deselected *", "abp"),
        (["hwtests", "--lf"], "the run was narrowed by --lf", "abp"),
        (["hwtests", "--ignore", "hwtests/nothing"], "the run was narrowed by --ignore", "abp"),
    ],
)
def test_narrowed_runs_record_a_narrowed_result(repo: Repo, args: list[str], reason: str, rigs: str) -> None:
    result = repo.run(*args)
    doc = repo.result(head(repo))
    assert doc is not None
    assert sorted(doc) == ["commit", "format", "narrowed"]  # no complete run, so nothing hwi publish would post
    [entry] = doc["narrowed"]
    assert entry["selected_rigs"] == ["a", "b", "p"]
    assert len(entry["reasons"]) == 1
    assert sorted(entry["rigs"]) == list(rigs)
    assert {"finished", "host", "no_rig"} <= set(entry)
    result.stdout.fnmatch_lines(
        [
            "pytest-hwi: recorded a narrowed run of * in *; hwi publish won't post it, as this wasn't a complete run:",
            f"  - {reason}",
        ]
    )


def test_narrowed_run_counts_what_it_ran(repo: Repo) -> None:
    """A narrowed run's rig groups count the tests that ran, with no rule that every test using the rig did."""
    result = repo.run("hwtests", "-k", "probe or both")
    result.assert_outcomes(passed=3, deselected=3)
    doc = repo.result(head(repo))
    assert doc is not None
    [entry] = doc["narrowed"]
    assert entry["reasons"] == ["3 test(s) deselected by -k, -m, --deselect or similar"]
    assert entry["no_rig"]["passed"] == 0
    assert {name: g["passed"] for name, g in entry["rigs"].items()} == {"a": 1, "b": 1, "p": 3}
    result.stdout.fnmatch_lines(
        [
            "pytest-hwi: recorded a narrowed run of * (hwi/a passed: 1 passed, hwi/b passed: 1 passed, hwi/p passed: 3 "
            "passed) in *"
        ]
    )


def test_narrowed_run_on_a_dirty_tree_writes_nothing(repo: Repo) -> None:
    (repo.path / "hwtests" / "notes.txt").write_text("untracked\n")
    result = repo.run("hwtests", "-k", "plain")
    assert repo.result(head(repo)) is None
    result.stdout.fnmatch_lines(
        [
            "pytest-hwi: no result written, as this wasn't a complete run:",
            "  - 5 test(s) deselected by -k, -m, --deselect or similar",
            "  - the working tree wasn't clean at the start and end (see `git status`)",
        ]
    )


def test_stopped_narrowed_run_writes_nothing(repo: Repo) -> None:
    (repo.path / "hwtests" / "test_a_fail.py").write_text("def test_fail():\n    assert False\n")
    repo.commit()
    result = repo.run("hwtests", "-x", "--hwi-keep-order", "-k", "fail or plain")
    assert repo.result(head(repo)) is None
    result.stdout.fnmatch_lines(["*1 of 2 selected tests didn't run to the end*"])


def test_narrowed_runs_keep_the_latest(repo: Repo) -> None:
    repo.run("hwtests", "-k", "plain")
    repo.run("hwtests", "-k", "board")
    doc = repo.result(head(repo))
    assert doc is not None
    assert [entry["reasons"][0].split()[0] for entry in doc["narrowed"]] == ["5", "4"]
    full = {"format": 2, "commit": "c", "narrowed": [{"n": n} for n in range(KEEP_NARROWED)]}
    assert [e["n"] for e in add_narrowed(full, "c", {"n": "new"})["narrowed"]] == [*range(1, KEEP_NARROWED), "new"]


def test_collect_only_is_silent(repo: Repo) -> None:
    result = repo.run("hwtests", "--collect-only")
    assert repo.result(head(repo)) is None
    assert "pytest-hwi:" not in result.stdout.str()


def test_stopped_run_writes_nothing(repo: Repo) -> None:
    (repo.path / "hwtests" / "test_a_fail.py").write_text("def test_fail():\n    assert False\n")
    repo.commit()
    result = repo.run("hwtests", "-x", "--hwi-keep-order")
    assert repo.result(head(repo)) is None
    result.stdout.fnmatch_lines(["*6 of 7 selected tests didn't run to the end*"])


def test_collection_error_writes_nothing(repo: Repo) -> None:
    (repo.path / "hwtests" / "test_broken.py").write_text("import nonexistent_module\n")
    repo.commit()
    result = repo.run("hwtests", "--continue-on-collection-errors")
    assert repo.result(head(repo)) is None
    result.stdout.fnmatch_lines(["*1 collection error(s)"])


def test_module_skipped_at_collection_narrows_the_run(repo: Repo) -> None:
    """A rig module that skips itself at import (`importorskip`) hides its tests, so the run isn't complete."""
    (repo.path / "hwtests" / "test_opt.py").write_text(
        "import pytest\n\npytest.importorskip('nonexistent_module')\n\ndef test_fail(board):\n    assert False\n"
    )
    repo.commit()
    result = repo.run("hwtests")
    result.assert_outcomes(passed=6, skipped=1)
    assert repo.complete(head(repo)) is None
    result.stdout.fnmatch_lines(
        [
            "*recorded a narrowed run of *, as this wasn't a complete run:",
            "  - hwtests/test_opt.py was skipped at collection (could not import 'nonexistent_module'*), so its tests"
            " didn't run",
        ]
    )
    result = repo.run("hwtests", "--hwi-check")
    result.stdout.fnmatch_lines(
        ["*this wouldn't be a complete run, so it would record a narrowed result*", "  - hwtests/test_opt.py was *"]
    )


def test_dirty_tree_writes_nothing(repo: Repo) -> None:
    (repo.path / "hwtests" / "notes.txt").write_text("untracked\n")
    result = repo.run("hwtests")
    assert repo.result(head(repo)) is None
    result.stdout.fnmatch_lines(["*the working tree wasn't clean at the start and end (see `git status`)"])


def test_untracked_files_count_whatever_the_git_config(repo: Repo) -> None:
    run_git(repo.path, "config", "status.showUntrackedFiles", "no")
    (repo.path / "hwtests" / "notes.txt").write_text("untracked\n")
    result = repo.run("hwtests")
    assert repo.result(head(repo)) is None
    result.stdout.fnmatch_lines(["*the working tree wasn't clean at the start and end (see `git status`)"])


def test_failed_write_fails_the_session(repo: Repo) -> None:
    (repo.out / "file").write_text("not a directory\n")
    (repo.path / "pyproject.toml").write_text(f'[tool.pytest.ini_options]\nhwi_results = "{repo.out}/file/r.json"\n')
    repo.commit()
    result = repo.run("hwtests")
    result.assert_outcomes(passed=6)
    assert result.ret == pytest.ExitCode.INTERNAL_ERROR
    result.stdout.fnmatch_lines([f"pytest-hwi: ERROR: couldn't write the result file {repo.out}/file/r.json: *"])


def test_tree_dirtied_during_run(repo: Repo) -> None:
    (repo.path / "hwtests" / "test_zz.py").write_text(
        "from pathlib import Path\n\ndef test_dirty():\n    (Path(__file__).parent / 'new.txt').write_text('x')\n"
    )
    repo.commit()
    result = repo.run("hwtests")
    assert repo.result(head(repo)) is None
    result.stdout.fnmatch_lines(["*wasn't clean at the end*"])


def test_head_moving_during_run(repo: Repo) -> None:
    (repo.path / "hwtests" / "test_zz.py").write_text(
        "import subprocess\n\n"
        "def test_commit():\n"
        "    subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@e', '-c', 'commit.gpgsign=false',\n"
        "                    'commit', '-q', '--allow-empty', '-m', 'x'], check=True)\n"
    )
    first = repo.commit()
    result = repo.run("hwtests")
    assert repo.result(first) is None
    assert repo.result(head(repo)) is None
    result.stdout.fnmatch_lines(["*HEAD moved during the run"])


def test_narrowed_run_leaves_complete_groups(repo: Repo) -> None:
    repo.run("hwtests")
    commit = head(repo)
    before = repo.result(commit)
    assert before is not None
    repo.run("hwtests", "-k", "plain")
    after = repo.result(commit)
    assert after is not None
    assert after.pop("narrowed")[0]["reasons"] == ["5 test(s) deselected by -k, -m, --deselect or similar"]
    assert after == before


def test_complete_runs_merge_rig_by_rig(repo: Repo) -> None:
    (repo.path / "hwtests" / "test_hw.py").write_text(
        "def test_plain():\n    pass\n\ndef test_board(board):\n    pass\n\ndef test_probe(probe):\n    pass\n"
    )
    commit = repo.commit()
    repo.run("hwtests", "--hwi-rigs", "a")
    repo.run("hwtests", "-k", "plain")
    first = repo.result(commit)
    assert first is not None
    repo.edit(commit, rigs={name: {**g, "finished": "2026-01-01T00:00:00Z"} for name, g in first["rigs"].items()})
    result = repo.run("hwtests", "--hwi-rigs", "b,p")
    result.stdout.fnmatch_lines(
        [
            "pytest-hwi: recorded * (hwi passed, hwi/b passed, hwi/p passed) in *; kept from earlier runs: hwi/a passed"
            " (2026-01-01T00:00:00Z on *)"
        ]
    )
    doc = repo.result(commit)
    assert doc is not None
    assert doc["selected_rigs"] == ["b", "p"]
    assert sorted(doc["rigs"]) == ["a", "b", "p"]
    assert doc["rigs"]["a"]["finished"] == "2026-01-01T00:00:00Z"
    assert doc["no_rig"]["finished"] == doc["rigs"]["b"]["finished"] == doc["finished"] != "2026-01-01T00:00:00Z"
    assert len(doc["narrowed"]) == 1

    repo.edit(commit, rigs={name: {**g, "finished": "2026-01-01T00:00:00Z"} for name, g in doc["rigs"].items()})
    repo.run("hwtests", "--hwi-rigs", "a")
    doc = repo.result(commit)
    assert doc is not None
    assert {name: g["finished"] == doc["finished"] for name, g in doc["rigs"].items()} == {
        "a": True,
        "b": False,
        "p": False,
    }


def test_rig_not_recordable_keeps_its_earlier_group(repo: Repo) -> None:
    repo.run("hwtests")
    commit = head(repo)
    before = repo.result(commit)
    assert before is not None
    repo.run("hwtests", "--hwi-rigs", "a,p")  # test_both[b] needs b too, so p isn't recorded
    doc = repo.result(commit)
    assert doc is not None
    assert doc["rigs"]["p"] == before["rigs"]["p"]
    assert doc["selected_rigs"] == ["a", "p"]


def test_format_1_file_is_merged(repo: Repo) -> None:
    commit = head(repo)
    old_group = {"outcome": "passed", "passed": 4, "failed": 0, "skipped": 0, "failures": []}
    repo.result_path(commit).write_text(
        json.dumps(
            {
                "commit": commit,
                "finished": "2026-01-01T00:00:00Z",
                "host": "old-bench",
                "selected_rigs": ["old"],
                "no_rig": old_group,
                "rigs": {"old": old_group},
            }
        )
    )
    repo.result_path(commit).chmod(0o600)
    repo.run("hwtests", "--hwi-rigs", "none")
    doc = repo.result(commit)
    assert doc is not None
    assert doc["format"] == 2
    assert doc["rigs"] == {"old": {**old_group, "finished": "2026-01-01T00:00:00Z", "host": "old-bench"}}
    assert doc["no_rig"]["passed"] == 1


@pytest.mark.parametrize(
    ("content", "mode", "why"),
    [
        ('{"commit": "0123456789abcdef", "no_rig": null, "rigs": {}}', 0o600, "it was for commit 0123456789ab"),
        (None, 0o666, "it is writable by other users *"),
        ("not json", 0o600, "it isn't valid JSON"),
        ('{"commit": "x", "rigs": []}', 0o600, "it isn't a pytest-hwi result file"),
    ],
)
def test_bad_earlier_file_is_replaced(repo: Repo, content: str | None, mode: int, why: str) -> None:
    commit = head(repo)
    path = repo.result_path(commit)
    old_group = {"outcome": "passed", "passed": 1, "failed": 0, "skipped": 0, "failures": []}
    path.write_text(content or json.dumps({"commit": commit, "no_rig": old_group, "rigs": {"old": old_group}}))
    path.chmod(mode)
    result = repo.run("hwtests", "--hwi-rigs", "none")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines([f"pytest-hwi: replaced {path}, as {why}", "pytest-hwi: recorded *"])
    doc = repo.result(commit)
    assert doc is not None
    assert doc["rigs"] == {}


def test_newer_format_is_left_alone(repo: Repo) -> None:
    commit = head(repo)
    text = json.dumps({"format": 3, "commit": commit, "rigs": {"a": {"something": "new"}}})
    repo.result_path(commit).write_text(text)
    repo.result_path(commit).chmod(0o600)
    for args in (["hwtests"], ["hwtests", "-k", "plain"]):
        result = repo.run(*args)
        assert result.ret == pytest.ExitCode.INTERNAL_ERROR
        result.stdout.fnmatch_lines(
            [f"pytest-hwi: ERROR: {repo.result_path(commit)} was written by a newer pytest-hwi (format 3); not changed"]
        )
        assert repo.result_path(commit).read_text() == text


WRITER = """
import sys, time
from pathlib import Path
from pytest_hwi.results import update_result

def change(doc):
    time.sleep(0.5)
    return {**doc, "commit": sys.argv[2], "rigs": {**doc.get("rigs", {}), sys.argv[3]: {}}}

update_result(Path(sys.argv[1]), sys.argv[2], change)
"""


def test_concurrent_writers_keep_each_others_groups(tmp_path: Path) -> None:
    path = tmp_path / "r.json"
    commit = "0" * 40
    writers = [subprocess.Popen([sys.executable, "-c", WRITER, str(path), commit, rig]) for rig in ("a", "b")]
    assert [w.wait(timeout=30) for w in writers] == [0, 0]
    assert sorted(json.loads(path.read_text())["rigs"]) == ["a", "b"]


def test_upgrade() -> None:
    group = {"outcome": "passed", "passed": 1, "failed": 0, "skipped": 0, "failures": []}
    old = {"commit": "c", "finished": "t", "host": "h", "selected_rigs": ["r"], "no_rig": group, "rigs": {"r": group}}
    new = upgrade(old)
    assert new["format"] == 2
    assert new["no_rig"] == new["rigs"]["r"] == {**group, "finished": "t", "host": "h"}
    assert upgrade(new) == new


def test_not_a_git_repo(bench: Bench) -> None:
    bench.conftest(RIGS, subdir="hwtests")
    (bench.path / "hwtests" / "test_hw.py").write_text(TESTS)
    bench.connect("a", "b", "p", subdir="hwtests")
    result = bench.pytester.runpytest("hwtests")
    result.stdout.fnmatch_lines(["*not in a git repository with a commit"])


def test_unrelated_runs_stay_quiet(repo: Repo) -> None:
    (repo.path / "tests").mkdir()
    (repo.path / "tests" / "test_unit.py").write_text("def test_unit():\n    pass\n")
    repo.commit()
    result = repo.run("tests")
    result.assert_outcomes(passed=1)
    assert "pytest-hwi" not in result.stdout.str()


def test_listing_previews_a_complete_run(repo: Repo) -> None:
    result = repo.run("hwtests", "--hwi-rigs", "?")
    result.stdout.fnmatch_lines(["  This would be a complete run, recording hwi, hwi/a, hwi/b, hwi/p"])
    result = repo.run("hwtests", "--hwi-rigs", "a,b,?")
    result.stdout.fnmatch_lines(
        [
            "  This would be a complete run, recording hwi",
            "  hwi/a wouldn't be recorded: hwtests/test_hw.py::test_both[[]a] also needs p",
            "  hwi/b wouldn't be recorded: hwtests/test_hw.py::test_both[[]b] also needs p",
        ]
    )
    assert repo.result(head(repo)) is None


def test_listing_previews_a_narrowed_run(repo: Repo) -> None:
    result = repo.run("hwtests/test_hw.py", "--hwi-rigs", "?")
    result.stdout.fnmatch_lines(
        [
            "  This wouldn't be a complete run, so it would record a narrowed result, which hwi publish doesn't post:",
            "    - the run's paths (hwtests/test_hw.py) aren't exactly hwi_paths (hwtests)",
        ]
    )
    assert repo.result(head(repo)) is None


def test_listing_previews_a_dirty_tree(repo: Repo) -> None:
    (repo.path / "hwtests" / "test_new.py").write_text("def test_new():\n    pass\n")
    result = repo.run("hwtests", "--hwi-rigs", "?")
    result.stdout.fnmatch_lines(
        [
            "  This wouldn't be a complete run, so it would record nothing:",
            "    - the working tree isn't clean (see `git status`)",
        ]
    )


def test_build_groups() -> None:
    tests = [
        ("t1", frozenset(), "passed"),
        ("t2", frozenset({"a"}), "failed"),
        ("t3", frozenset({"a", "b"}), "skipped"),
        ("t4", frozenset({"b"}), "passed"),
    ]
    no_rig, rigs = build_groups(tests, {"a", "b"}, {"b"})
    assert no_rig == Group(passed=1)
    assert rigs == {"a": Group(failed=1, skipped=1, failures=["t2"])}
    assert build_groups([], {"a"}, set()) == (Group(), {})


def test_write_atomic(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "r.json"
    write_atomic(path, {"x": 1})
    write_atomic(path, {"x": 2})
    assert json.loads(path.read_text()) == {"x": 2}
    assert [p.name for p in path.parent.iterdir()] == ["r.json"]
