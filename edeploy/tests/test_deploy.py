"""`edeploy deploy`, end to end against the fake cargo, a temporary inventory and probectl's fake probe-rs."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

import edeploy.cli
from edeploy.cli import main
from edeploy_fixtures import *  # noqa: F403
from edeploy_fixtures import Cargo, FakeBench, PostBuild, write_settings
from probectl import holder_info

CHIP = "nRF52833_xxAA"
SPEC = "nrf52833"


@pytest.fixture
def no_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not on a terminal: a prompt fails the test."""

    def ask(found: object) -> object:
        raise AssertionError("prompted without a terminal")

    monkeypatch.setattr(edeploy.cli, "_interactive", lambda: False)
    monkeypatch.setattr(edeploy.cli, "_ask_board", ask)


@pytest.fixture
def one(bench: FakeBench, no_terminal: None) -> FakeBench:
    """A probe `swd4` with `nrf52833-3` on port 0, with the spec nrf52833, its firmware logging two lines."""
    bench.probe("swd4", "SER4")
    bench.board("nrf52833-3", CHIP, at=("swd4", 0), spec=SPEC, logs=["INFO  on", "INFO  off"])
    return bench


def elf(project: Path) -> str:
    return str(project / "target" / "thumbv7em-none-eabihf" / "release" / "blinky")


def test_deploy(project: Path, cargo: Cargo, one: FakeBench, capfd: pytest.CaptureFixture[str]) -> None:
    assert main(["deploy", "--spec", "nrf52833"]) == 0
    out = capfd.readouterr()
    assert out.out == "INFO  on\nINFO  off\n"
    assert "Board nrf52833-3 on swd4.0\n" in out.err
    assert "+ BOARDSPEC_BOARD=nrf52833" in out.err
    assert f"run --chip {CHIP} --probe 1209:0001-0:SER4 --non-interactive {elf(project)}\n" in out.err
    [run] = one.runs()
    assert run["argv"] == ["run", "--chip", CHIP, "--probe", "1209:0001-0:SER4", "--non-interactive", elf(project)]
    assert run["env"]["PROBECTL_BOARD"] == "nrf52833-3"
    assert run["held"] == ["port/swd4.0"]
    assert one.bench.status() == []
    assert len(cargo.calls()) == 1


def test_the_lease_names_edeploy(project: Path, cargo: Cargo, one: FakeBench, monkeypatch: pytest.MonkeyPatch) -> None:
    holders = []
    real = edeploy.boards.leased

    def spy(bench: object, board: object, holder: dict[str, object], **kw: object) -> object:
        holders.append(holder)
        return real(bench, board, holder, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(edeploy.boards, "leased", spy)
    assert main(["deploy", "--spec", "nrf52833"]) == 0
    assert "project" not in holders[0]
    assert holders[0]["repo"] == holders[0]["worktree"] == str(Path.cwd())
    assert holders[0]["purpose"] == "edeploy deploy blinky --spec nrf52833"


def test_no_monitor(project: Path, cargo: Cargo, one: FakeBench, capfd: pytest.CaptureFixture[str]) -> None:
    assert main(["deploy", "--spec", "nrf52833", "--no-monitor"]) == 0
    assert capfd.readouterr().out == ""
    [run] = one.runs()
    assert run["argv"][0] == "download"
    assert run["argv"][-2:] == ["--reset", elf(project)]


def test_allow_erase_all(project: Path, cargo: Cargo, bench: FakeBench, no_terminal: None) -> None:
    bench.probe("swd4", "SER4")
    bench.board("nrf52833-3", CHIP, at=("swd4", 0), spec=SPEC, locked=True)
    assert main(["deploy", "--spec", "nrf52833"]) == 1
    assert main(["deploy", "--spec", "nrf52833", "--allow-erase-all"]) == 0
    assert "--allow-erase-all" in bench.runs()[-1]["argv"]
    assert bench.bench.status() == []


def test_no_board_with_the_spec(
    project: Path, cargo: Cargo, bench: FakeBench, no_terminal: None, capfd: pytest.CaptureFixture[str]
) -> None:
    bench.probe("swd4", "SER4")
    bench.board("nrf52833-3", CHIP, at=("swd4", 0))
    assert main(["deploy", "--spec", "nrf52833"]) == 1
    assert capfd.readouterr().err == (
        "edeploy: no board with the spec nrf52833 is on a probe that's on USB. Set a board wired as the spec "
        "says: probectl board set BOARD --spec nrf52833\n"
    )
    assert cargo.calls() == []
    assert bench.runs() == []


def test_no_inventory(project: Path, cargo: Cargo, capfd: pytest.CaptureFixture[str]) -> None:
    assert main(["deploy", "--spec", "nrf52833"]) == 1
    assert "no board with the spec nrf52833" in capfd.readouterr().err
    assert cargo.calls() == []


def test_several_boards_not_on_a_terminal(
    project: Path, cargo: Cargo, one: FakeBench, capfd: pytest.CaptureFixture[str]
) -> None:
    one.board("nrf52833-4", CHIP, at=("swd4", 1), spec=SPEC)
    assert main(["deploy", "--spec", "nrf52833"]) == 1
    assert capfd.readouterr().err == ("edeploy: several boards fit (nrf52833-3, nrf52833-4): name one with --board\n")
    assert cargo.calls() == []


def test_several_boards_on_a_terminal(
    project: Path, cargo: Cargo, bench: FakeBench, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    bench.probe("swd4", "SER4")
    bench.board("a", CHIP, at=("swd4", 0), spec=SPEC)
    bench.board("b", CHIP, at=("swd4", 1), spec=SPEC, tags={"ws2812", "erase"}, description="the WS2812 one")
    monkeypatch.setattr(edeploy.cli, "_interactive", lambda: True)
    monkeypatch.setattr("sys.stdin", io.StringIO("3\nb\n"))
    with bench.bench.lease_board("a", holder_info(purpose="a test suite")):
        assert main(["deploy", "--spec", "nrf52833", "--no-monitor"]) == 0
    err = capfd.readouterr().err
    assert "  1) a  swd4.0  nrf52833  in use by pid" in err
    assert "  2) b  swd4.1  nrf52833  tags erase ws2812  the WS2812 one  free\n" in err
    assert "not one of the boards above: 3" in err
    assert bench.runs()[0]["env"]["PROBECTL_BOARD"] == "b"


def test_a_named_board(project: Path, cargo: Cargo, one: FakeBench) -> None:
    one.board("nrf52833-4", CHIP, at=("swd4", 1), spec=SPEC)
    assert main(["deploy", "--spec", "nrf52833", "--board", "nrf52833-4"]) == 0
    assert one.runs()[0]["env"]["PROBECTL_BOARD"] == "nrf52833-4"


def test_a_named_board_without_the_spec(
    project: Path, cargo: Cargo, one: FakeBench, capfd: pytest.CaptureFixture[str]
) -> None:
    one.board("bare", CHIP, at=("swd4", 1))
    assert main(["deploy", "--spec", "nrf52833", "--board", "bare"]) == 1
    assert "board bare has no spec, not nrf52833" in capfd.readouterr().err
    assert cargo.calls() == []
    assert one.runs() == []


def test_a_board_in_use(project: Path, cargo: Cargo, one: FakeBench, capfd: pytest.CaptureFixture[str]) -> None:
    with one.bench.lease_board("nrf52833-3", holder_info(purpose="hw tests", repo="/src/example")):
        assert main(["deploy", "--spec", "nrf52833"]) == 75
    err = capfd.readouterr().err
    assert "edeploy: board nrf52833-3 (swd4.0) is in use by pid" in err
    assert "purpose hw tests, repo /src/example" in err
    assert err.endswith(". Pass --wait to wait\n")
    assert len(cargo.calls()) == 1
    assert one.runs() == []


def test_wait(
    project: Path, cargo: Cargo, one: FakeBench, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    other = one.bench.lease_board("nrf52833-3", holder_info(purpose="hw tests"))
    say = edeploy.cli._say

    def release_on_wait(*parts: str | tuple[str, str]) -> None:
        say(*parts)
        if str(parts[0]).startswith("waiting for"):
            other.release()

    monkeypatch.setattr(edeploy.cli, "_say", release_on_wait)
    assert main(["deploy", "--spec", "nrf52833", "--wait"]) == 0
    assert "purpose hw tests" in capfd.readouterr().err
    assert len(one.runs()) == 1


def test_under_a_caller_lease(
    project: Path, cargo: Cargo, one: FakeBench, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PROBECTL_PORT", "swd4.0")
    monkeypatch.setenv("PROBECTL_BOARD", "nrf52833-3")
    monkeypatch.setenv("PROBE_RS_PROBE", "1209:0001-0:SER4")
    assert main(["deploy", "--spec", "nrf52833", "--no-monitor"]) == 0
    assert "Board nrf52833-3, under the caller's lease" in capfd.readouterr().err
    [run] = one.runs()
    assert run["held"] == []
    assert "1209:0001-0:SER4" in run["argv"]
    assert main(["deploy", "--spec", "nrf52833", "--board", "other"]) == 1
    assert "running under a lease of board nrf52833-3, not other" in capfd.readouterr().err


def test_under_a_caller_lease_of_a_board_without_the_spec(
    project: Path, cargo: Cargo, one: FakeBench, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    one.board("bare", CHIP, at=("swd4", 1))
    monkeypatch.setenv("PROBECTL_PORT", "swd4.1")
    monkeypatch.setenv("PROBECTL_BOARD", "bare")
    monkeypatch.setenv("PROBE_RS_PROBE", "1209:0001-1:SER4")
    assert main(["deploy", "--spec", "nrf52833"]) == 1
    assert "board bare has no spec" in capfd.readouterr().err
    assert cargo.calls() == []


def test_ctrl_c_while_monitoring(project: Path, cargo: Cargo, bench: FakeBench, no_terminal: None) -> None:
    bench.probe("swd4", "SER4")
    bench.board("nrf52833-3", CHIP, at=("swd4", 0), spec=SPEC, logs=["INFO  on"], interrupt=True)
    assert main(["deploy", "--spec", "nrf52833"]) == 0
    assert bench.bench.status() == []


def test_a_failing_flash(
    project: Path, cargo: Cargo, bench: FakeBench, no_terminal: None, capfd: pytest.CaptureFixture[str]
) -> None:
    bench.probe("swd4", "SER4")
    bench.board("nrf52833-3", CHIP, at=("swd4", 0), spec=SPEC, flash_error="Error: no ack")
    assert main(["deploy", "--spec", "nrf52833"]) == 1
    assert capfd.readouterr().err.endswith("Error: no ack\nedeploy: probe-rs run failed (exit status 1)\n")
    assert bench.bench.status() == []


def test_a_failing_build_takes_no_lease(project: Path, cargo: Cargo, one: FakeBench) -> None:
    cargo.set(exit=101)
    assert main(["deploy", "--spec", "nrf52833"]) == 1
    assert one.runs() == []


def test_a_spec_without_a_chip(project: Path, cargo: Cargo, one: FakeBench, capfd: pytest.CaptureFixture[str]) -> None:
    (project / "specs" / "bare.yaml").write_text("rust:\n  target: thumbv7em-none-eabihf\n")
    assert main(["deploy", "--spec", "bare"]) == 1
    err = capfd.readouterr().err
    assert f"edeploy: {project / 'specs' / 'bare.yaml'}: " in err
    assert "probe.chip" in err
    assert cargo.calls() == []


WRIST = '\n[package.metadata.edeploy.builds.wrist]\nspec = "nrf52833"\nfeatures = ["epd"]\n'


def spy_holders(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    holders: list[dict[str, object]] = []
    real = edeploy.boards.leased

    def spy(bench: object, board: object, holder: dict[str, object], **kw: object) -> object:
        holders.append(holder)
        return real(bench, board, holder, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(edeploy.boards, "leased", spy)
    return holders


def test_deploy_a_build(
    project: Path, cargo: Cargo, one: FakeBench, post_build: PostBuild, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_settings(project, post_build.setting() + WRIST)
    holders = spy_holders(monkeypatch)
    assert main(["deploy", "wrist", "--no-monitor"]) == 0
    argv = cargo.calls()[0]["argv"]
    assert argv[argv.index("--features") + 1] == "nrf52833,epd"
    [step] = post_build.calls()
    assert step["argv"] == [elf(project)]
    assert step["env"]["EDEPLOY_BUILD"] == "wrist"
    [run] = one.runs()
    assert run["argv"][-1] == elf(project)
    assert holders[0]["purpose"] == "edeploy deploy wrist (blinky, --spec nrf52833)"


def test_a_failing_post_build_flashes_nothing_and_takes_no_lease(
    project: Path,
    cargo: Cargo,
    one: FakeBench,
    post_build: PostBuild,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    write_settings(project, post_build.setting())
    monkeypatch.setenv("FAKE_POST_BUILD_EXIT", "2")
    holders = spy_holders(monkeypatch)
    assert main(["deploy", "--spec", "nrf52833"]) == 1
    assert "edeploy: post-build step failed (exit status 2): " in capfd.readouterr().err
    assert one.runs() == []
    assert holders == []
    assert one.bench.status() == []


def test_a_failing_post_build_under_a_caller_lease(
    project: Path,
    cargo: Cargo,
    one: FakeBench,
    post_build: PostBuild,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_settings(project, post_build.setting())
    monkeypatch.setenv("FAKE_POST_BUILD_EXIT", "2")
    monkeypatch.setenv("PROBECTL_PORT", "swd4.0")
    monkeypatch.setenv("PROBECTL_BOARD", "nrf52833-3")
    monkeypatch.setenv("PROBE_RS_PROBE", "1209:0001-0:SER4")
    with one.bench.lease_board("nrf52833-3", holder_info(purpose="probectl run")):
        assert main(["deploy", "--spec", "nrf52833"]) == 1
        assert one.runs() == []
        assert len(one.bench.status()) == 1
    assert len(post_build.calls()) == 1


def test_tags_from_the_build_and_the_option(
    project: Path, cargo: Cargo, one: FakeBench, capfd: pytest.CaptureFixture[str]
) -> None:
    """A build's tags and --tag both narrow the boards: only one with all of them is flashed."""
    write_settings(project, '\n[package.metadata.edeploy.builds.wrist]\nspec = "nrf52833"\ntags = ["epd"]\n')
    one.board("nrf52833-4", CHIP, at=("swd4", 1), spec=SPEC, tags={"epd", "clock"})
    assert main(["deploy", "wrist", "--no-monitor"]) == 0
    assert main(["deploy", "--spec", "nrf52833", "--tag", "clock", "--no-monitor"]) == 0
    assert [r["env"]["PROBECTL_BOARD"] for r in one.runs()] == ["nrf52833-4", "nrf52833-4"]
    capfd.readouterr()
    assert main(["deploy", "wrist", "--tag", "audio"]) == 1
    assert capfd.readouterr().err.startswith(
        "edeploy: no board with the spec nrf52833 tagged audio, epd is on a probe that's on USB "
        "(nrf52833-3, nrf52833-4 have the spec)."
    )
