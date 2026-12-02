"""Tests for `hwi publish`, against a fake GitHub API server."""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from pytest_hwi import github as github_module
from pytest_hwi.cli import describe, main, read_ini
from pytest_hwi.github import GITHUB_API, GitHubError, Repo, Token, api_base, find_token, parse_remote

from .conftest import Bench, git_commit_all, init_repo, run_git


class FakeGitHub:
    """Records commit status requests and answers them with `status_code` (and `location`, for a redirect)."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status_code = 201
        self.location: str | None = None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append({"path": self.path, "auth": self.headers["Authorization"], "body": body})
                payload = b'{"message": "No commit found for SHA"}' if fake.status_code == 422 else b"{}"
                self.send_response(fake.status_code)
                self.send_header("Content-Type", "application/json")
                if fake.location:
                    self.send_header("Location", fake.location)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def statuses(self) -> list[tuple[str, str, str]]:
        """`(context, state, description)` for each request, in order."""
        return [(r["body"]["context"], r["body"]["state"], r["body"]["description"]) for r in self.requests]


@pytest.fixture(autouse=True)
def no_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the real `gh` and SSH config out of the tests, and start with no token variables."""
    monkeypatch.setattr(github_module, "gh_token", lambda host: None)
    monkeypatch.setattr(github_module, "ssh_hostname", lambda alias: None)
    monkeypatch.delenv("HWI_GITHUB_API", raising=False)
    for var in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    """A running fake GitHub, with the API URL and its token pointed at it, and a github.com token it mustn't get."""
    fake = FakeGitHub()
    thread = threading.Thread(target=fake.server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("HWI_GITHUB_API", fake.url)
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "tok")
    monkeypatch.setenv("GH_TOKEN", "github-tok")
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    """A committed repo with a GitHub origin, as the current directory, and its commit hash."""
    root = tmp_path / "repo"
    root.mkdir()
    init_repo(root)
    (root / "pyproject.toml").write_text(f'[tool.pytest.ini_options]\nhwi_results = "{tmp_path}/r-{{commit}}.json"\n')
    sha = git_commit_all(root)
    run_git(root, "remote", "add", "origin", "git@github.com:acme/widget.git")
    monkeypatch.chdir(root)
    return root, sha


def write_result(path: Path, commit: str, **groups: Any) -> None:
    doc = {"commit": commit, "selected_rigs": sorted(groups.get("rigs", {})), "no_rig": None, "rigs": {}, **groups}
    path.write_text(json.dumps(doc))
    path.chmod(0o644)


def group(passed: int = 0, failed: int = 0, skipped: int = 0, failures: tuple[str, ...] = ()) -> dict[str, Any]:
    outcome = "failed" if failed else "passed"
    return {"outcome": outcome, "passed": passed, "failed": failed, "skipped": skipped, "failures": list(failures)}


def test_publish_sets_one_status_per_group(
    github: FakeGitHub, checkout: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    root, sha = checkout
    write_result(
        root.parent / f"r-{sha}.json",
        sha,
        no_rig=group(passed=12, skipped=1),
        rigs={
            "nrf52833": group(
                passed=6, failed=1, skipped=1, failures=("hwtests/test_stage0.py::test_boots[nrf52833]",)
            ),
            "esp32_swd": group(passed=7),
        },
    )
    assert main(["publish"]) == 0
    assert github.statuses == [
        ("hwi", "success", "12 passed, 1 skipped"),
        ("hwi/nrf52833", "failure", "6 passed, 1 failed, 1 skipped: test_boots[nrf52833]"),
        ("hwi/esp32_swd", "success", "7 passed"),
    ]
    assert {r["path"] for r in github.requests} == {f"/repos/acme/widget/statuses/{sha}"}
    assert {r["auth"] for r in github.requests} == {"Bearer tok"}
    assert "published 3 status(es) on acme/widget@" in capsys.readouterr().out


def test_publish_flags(github: FakeGitHub, checkout: tuple[Path, str], tmp_path: Path) -> None:
    root, first = checkout
    second = git_commit_all(root, "second")
    write_result(tmp_path / f"other-{first}.json", first, rigs={"a": group(passed=1)})
    assert (
        main(["publish", "--commit", "HEAD~1", "--results", f"{tmp_path}/other-{{commit}}.json", "--context", "hw"])
        == 0
    )
    assert github.statuses == [("hw/a", "success", "1 passed")]
    assert github.requests[0]["path"].endswith(first)
    assert second != first


def test_context_from_pyproject(github: FakeGitHub, checkout: tuple[Path, str], tmp_path: Path) -> None:
    root, sha = checkout
    (root / "pyproject.toml").write_text(
        f'[tool.pytest.ini_options]\nhwi_results = "{tmp_path}/x-{{commit}}.json"\nhwi_context = "bench"\n'
    )
    write_result(tmp_path / f"x-{sha}.json", sha, no_rig=group(passed=1))
    assert main(["publish"]) == 0
    assert github.statuses == [("bench", "success", "1 passed")]


def test_missing_result_posts_nothing(
    github: FakeGitHub, checkout: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["publish"]) == 1
    assert github.requests == []
    assert "no result file for" in capsys.readouterr().err


def test_mismatched_result_posts_nothing(
    github: FakeGitHub, checkout: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    root, sha = checkout
    write_result(root.parent / f"r-{sha}.json", "0" * 40, no_rig=group(passed=1))
    assert main(["publish"]) == 1
    assert github.requests == []
    assert f"is for commit 000000000000, not {sha[:12]}" in capsys.readouterr().err


def test_github_error(github: FakeGitHub, checkout: tuple[Path, str], capsys: pytest.CaptureFixture[str]) -> None:
    root, sha = checkout
    write_result(root.parent / f"r-{sha}.json", sha, no_rig=group(passed=1))
    github.status_code = 422
    assert main(["publish"]) == 1
    err = capsys.readouterr().err
    assert "HTTP 422: No commit found for SHA" in err
    assert "pushed to acme/widget" in err


def test_no_origin(github: FakeGitHub, checkout: tuple[Path, str], capsys: pytest.CaptureFixture[str]) -> None:
    root, sha = checkout
    run_git(root, "remote", "remove", "origin")
    write_result(root.parent / f"r-{sha}.json", sha, no_rig=group(passed=1))
    assert main(["publish"]) == 1
    assert "no `origin` remote" in capsys.readouterr().err


def test_run_then_publish(bench: Bench, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = bench.path
    init_repo(root)
    out = tmp_path / "out"
    (root / "pyproject.toml").write_text(f'[tool.pytest.ini_options]\nhwi_results = "{out}/{{commit}}.json"\n')
    bench.conftest("board = rig_fixture(FileRig('a'))\n", subdir="hwtests")
    (root / "hwtests" / "test_hw.py").write_text(
        "def test_plain():\n    pass\n\ndef test_board(board):\n    assert False\n"
    )
    bench.connect("a", subdir="hwtests")
    git_commit_all(root)
    run_git(root, "remote", "add", "origin", "https://github.com/acme/widget.git")
    bench.pytester.runpytest("hwtests").assert_outcomes(passed=1, failed=1)
    monkeypatch.chdir(root)
    assert main(["publish"]) == 0
    assert github.statuses == [("hwi", "success", "1 passed"), ("hwi/a", "failure", "0 passed, 1 failed: test_board")]


def test_publish_kept_groups_say_when(
    github: FakeGitHub, checkout: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    root, sha = checkout
    now, earlier = "2026-11-23T14:53:01Z", "2026-11-23T13:40:22Z"
    write_result(
        root.parent / f"r-{sha}.json",
        sha,
        format=2,
        finished=now,
        no_rig={**group(passed=2), "finished": now},
        rigs={"a": {**group(passed=3), "finished": now}, "b": {**group(passed=4), "finished": earlier}},
        narrowed=[{"finished": now, "reasons": ["narrowed"], "no_rig": group(), "rigs": {"c": group(passed=1)}}],
    )
    assert main(["publish"]) == 0
    assert github.statuses == [
        ("hwi", "success", "2 passed"),
        ("hwi/a", "success", "3 passed"),
        ("hwi/b", "success", "4 passed"),
    ]
    out = capsys.readouterr().out
    assert "hwi/a: success (3 passed)\n" in out
    assert f"hwi/b: success (4 passed), from an earlier run at {earlier}\n" in out


def test_publish_only_narrowed_runs(
    github: FakeGitHub, checkout: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    root, sha = checkout
    path = root.parent / f"r-{sha}.json"
    entry = {"no_rig": group(), "rigs": {"a": group(passed=1)}}
    narrowed = [
        {**entry, "finished": "2026-11-23T04:00:00Z", "reasons": ["older"]},
        {**entry, "finished": "2026-11-23T04:40:10Z", "reasons": ["1 test(s) deselected by -k", "other"]},
    ]
    path.write_text(json.dumps({"format": 2, "commit": sha, "narrowed": narrowed}))
    path.chmod(0o600)
    assert main(["publish"]) == 1
    assert github.requests == []
    assert (
        f"only narrowed runs are recorded for {sha[:12]} (the latest at 2026-11-23T04:40:10Z: 1 test(s) deselected by"
        " -k). Run the full hardware suite on a clean tree at this commit, then publish again"
    ) in capsys.readouterr().err


def test_publish_refuses_newer_format(
    github: FakeGitHub, checkout: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    root, sha = checkout
    write_result(root.parent / f"r-{sha}.json", sha, format=3, no_rig=group(passed=1))
    assert main(["publish"]) == 1
    assert github.requests == []
    assert "was written by a newer pytest-hwi (format 3; this one reads up to 2)" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:acme/widget.git", Repo("github.com", "acme", "widget")),
        ("ssh://git@github.com/acme/widget.git", Repo("github.com", "acme", "widget")),
        ("ssh://git@ghe.corp:2222/acme/widget", Repo("ghe.corp", "acme", "widget")),
        ("https://github.com/acme/widget", Repo("github.com", "acme", "widget")),
        ("https://user@github.com/acme/widget.git/", Repo("github.com", "acme", "widget")),
        ("/var/git/widget", None),
    ],
)
def test_parse_remote(url: str, expected: Repo | None) -> None:
    assert parse_remote(url) == expected


def test_api_base(monkeypatch: pytest.MonkeyPatch) -> None:
    assert api_base(Repo("github.com", "a", "b")) == GITHUB_API
    assert api_base(Repo("ssh.github.com", "a", "b", ssh=True)) == GITHUB_API
    with pytest.raises(
        GitHubError, match=re.escape("set HWI_GITHUB_API to its API URL (usually https://ghe.corp/api/v3)")
    ):
        api_base(Repo("ghe.corp", "a", "b"))
    monkeypatch.setenv("HWI_GITHUB_API", "https://ghe.corp/api/v3/")
    assert api_base(Repo("ghe.corp", "a", "b")) == "https://ghe.corp/api/v3"
    monkeypatch.setenv("HWI_GITHUB_API", "ghe.corp/api/v3")
    with pytest.raises(GitHubError, match="HWI_GITHUB_API must be an http"):
        api_base(Repo("ghe.corp", "a", "b"))


def test_tokens_go_only_to_their_own_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "github-tok")
    assert find_token(GITHUB_API) == Token("github-tok", "GITHUB_TOKEN")
    assert find_token("https://ghe.corp/api/v3") is None
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "ghe-tok")
    assert find_token("https://ghe.corp/api/v3") == Token("ghe-tok", "GH_ENTERPRISE_TOKEN")
    monkeypatch.delenv("GITHUB_TOKEN")
    assert find_token(GITHUB_API) is None


def test_github_token_not_sent_to_another_api(
    github: FakeGitHub, checkout: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, sha = checkout
    write_result(root.parent / f"r-{sha}.json", sha, no_rig=group(passed=1))
    monkeypatch.delenv("GH_ENTERPRISE_TOKEN")
    assert main(["publish"]) == 1
    assert github.requests == []
    assert f"no token for {github.url}: set GH_ENTERPRISE_TOKEN" in capsys.readouterr().err


def test_other_host_needs_api_named(
    checkout: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, sha = checkout
    run_git(root, "remote", "set-url", "origin", "https://gitlab.com/acme/widget.git")
    monkeypatch.setenv("GH_TOKEN", "github-tok")
    write_result(root.parent / f"r-{sha}.json", sha, no_rig=group(passed=1))
    assert main(["publish"]) == 1
    err = capsys.readouterr().err
    assert "origin is on gitlab.com, not github.com" in err
    assert "set HWI_GITHUB_API" in err


def test_ssh_alias(
    github: FakeGitHub,
    checkout: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, sha = checkout
    run_git(root, "remote", "set-url", "origin", "git@gh-work:acme/widget.git")
    write_result(root.parent / f"r-{sha}.json", sha, no_rig=group(passed=1))
    monkeypatch.delenv("HWI_GITHUB_API")
    assert main(["publish"]) == 1
    assert "If gh-work is an SSH host alias for github.com, set HWI_GITHUB_API=https://api.github.com" in (
        capsys.readouterr().err
    )
    monkeypatch.setattr(github_module, "ssh_hostname", lambda alias: "github.com" if alias == "gh-work" else None)
    assert main(["publish"]) == 1
    assert "origin's host gh-work is an SSH alias for github.com: set HWI_GITHUB_API=https://api.github.com" in (
        capsys.readouterr().err
    )
    monkeypatch.setenv("HWI_GITHUB_API", github.url)
    assert main(["publish"]) == 0
    assert github.requests[0]["path"] == f"/repos/acme/widget/statuses/{sha}"


def test_redirect_not_followed(
    github: FakeGitHub, checkout: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    root, sha = checkout
    write_result(root.parent / f"r-{sha}.json", sha, no_rig=group(passed=1))
    github.status_code = 302
    github.location = f"{github.url}/elsewhere"
    assert main(["publish"]) == 1
    assert [r["path"] for r in github.requests] == [f"/repos/acme/widget/statuses/{sha}"]
    err = capsys.readouterr().err
    assert f"HTTP 302. The API redirected to {github.url}/elsewhere; hwi publish doesn't follow redirects" in err


def test_refuses_result_others_could_write(
    github: FakeGitHub, checkout: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, sha = checkout
    path = root.parent / f"r-{sha}.json"
    write_result(path, sha, no_rig=group(passed=1))
    path.chmod(0o664)
    assert main(["publish"]) == 1
    assert "it is writable by other users (-rw-rw-r--); `chmod go-w` it" in capsys.readouterr().err
    path.chmod(0o600)
    me = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: me + 1)
    assert main(["publish"]) == 1
    assert f"it belongs to another user (uid {me})" in capsys.readouterr().err
    monkeypatch.setattr(os, "geteuid", lambda: me)
    path.unlink()
    os.mkfifo(path, 0o600)
    assert main(["publish"]) == 1
    assert "it isn't a regular file" in capsys.readouterr().err
    assert github.requests == []


def test_default_result_file_is_in_git_dir(bench: Bench, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    root = bench.path
    init_repo(root)
    bench.conftest("board = rig_fixture(FileRig('a'))\n", subdir="hwtests")
    (root / "hwtests" / "test_hw.py").write_text("def test_board(board):\n    pass\n")
    bench.connect("a", subdir="hwtests")
    sha = git_commit_all(root)
    run_git(root, "remote", "add", "origin", "https://github.com/acme/widget.git")
    bench.pytester.runpytest("hwtests").assert_outcomes(passed=1)
    path = root / ".git" / "pytest-hwi" / f"{sha}.json"
    assert json.loads(path.read_text())["commit"] == sha
    assert path.stat().st_mode & 0o077 == 0
    monkeypatch.chdir(root / "hwtests")
    assert main(["publish"]) == 0
    assert github.statuses == [
        ("hwi", "success", "complete run; no tests without a rig"),
        ("hwi/a", "success", "1 passed"),
    ]


def test_relative_results_are_relative_to_the_top_level(
    bench: Bench, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = bench.path
    init_repo(root)
    with (root / ".gitignore").open("a") as f:
        f.write("out/\n")
    (root / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\nhwi_paths = ["."]\nhwi_results = "out/{commit}.json"\n'
    )
    bench.conftest("", subdir="hwtests")
    (root / "hwtests" / "test_hw.py").write_text("def test_plain():\n    pass\n")
    sha = git_commit_all(root)
    run_git(root, "remote", "add", "origin", "https://github.com/acme/widget.git")
    # pytest's rootdir is hwtests/, but the result goes under the repository's top level.
    result = bench.pytester.runpytest("--rootdir=hwtests", "hwtests")
    result.assert_outcomes(passed=1)
    assert (root / "out" / f"{sha}.json").exists()
    assert not (root / "hwtests" / "out").exists()
    monkeypatch.chdir(root / "hwtests")
    assert main(["publish"]) == 0
    assert github.statuses == [("hwi", "success", "1 passed")]


def test_describe_fits_github_limit() -> None:
    failures = tuple(f"hwtests/test_x.py::test_{i:03d}[nrf52833]" for i in range(20))
    text = describe(group(passed=3, failed=20, failures=failures))
    assert text.startswith("3 passed, 20 failed: test_000[nrf52833], test_001[nrf52833]")
    assert len(text) == 140
    assert text.endswith("…")


def test_describe_empty_no_rig_group() -> None:
    assert describe(group()) == "complete run; no tests without a rig"


def test_publish_empty_no_rig_group(github: FakeGitHub, checkout: tuple[Path, str]) -> None:
    root, sha = checkout
    write_result(root.parent / f"r-{sha}.json", sha, no_rig=group(), rigs={"a": group(passed=2)})
    assert main(["publish"]) == 0
    assert github.statuses == [
        ("hwi", "success", "complete run; no tests without a rig"),
        ("hwi/a", "success", "2 passed"),
    ]


def test_read_ini(tmp_path: Path) -> None:
    assert read_ini(tmp_path) == {}
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest]\nhwi_context = "native"\nhwi_results = "r.json"\n'
        '[tool.pytest.ini_options]\nhwi_context = "ini"\n'
    )
    assert read_ini(tmp_path) == {"hwi_context": "ini", "hwi_results": "r.json"}


def test_no_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    assert "publish" in capsys.readouterr().out
