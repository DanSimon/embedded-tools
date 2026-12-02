"""`edeploy monitor`, end to end against the fake cargo, a temporary inventory and probectl's fake probe-rs."""

from __future__ import annotations

from pathlib import Path

import pytest

import edeploy.cli
from edeploy.cli import main
from edeploy_fixtures import *  # noqa: F403
from edeploy_fixtures import Cargo, FakeBench, write_settings
from probectl import holder_info

CHIP = "nRF52833_xxAA"
LABEL = {"blinky": "nrf52833"}
SELECTOR = "1209:0001-0:SER4"


@pytest.fixture
def no_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not on a terminal: a prompt fails the test."""

    def ask(found: object) -> object:
        raise AssertionError("prompted without a terminal")

    monkeypatch.setattr(edeploy.cli, "_interactive", lambda: False)
    monkeypatch.setattr(edeploy.cli, "_ask_board", ask)


@pytest.fixture
def one(bench: FakeBench, no_terminal: None) -> FakeBench:
    """A probe `swd4` with `nrf52833-3` on port 0, labelled blinky=nrf52833, its firmware logging two lines."""
    bench.probe("swd4", "SER4")
    bench.board("nrf52833-3", CHIP, at=("swd4", 0), labels=LABEL, logs=["INFO  on", "INFO  off"])
    return bench


def elf(project: Path) -> str:
    return str(project / "target" / "thumbv7em-none-eabihf" / "release" / "blinky")


def test_monitor(
    project: Path, cargo: Cargo, one: FakeBench, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    holders = []
    real = edeploy.boards.leased

    def spy(bench: object, board: object, holder: dict[str, object], **kw: object) -> object:
        holders.append(holder)
        return real(bench, board, holder, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(edeploy.boards, "leased", spy)
    assert main(["monitor", "--spec", "nrf52833"]) == 0
    out = capfd.readouterr()
    assert out.out == "INFO  on\nINFO  off\n"
    assert "Board nrf52833-3 on swd4.0\n" in out.err
    assert "Programming" not in out.err
    [run] = one.runs()
    assert run["argv"] == ["attach", "--chip", CHIP, "--probe", SELECTOR, "--non-interactive", elf(project)]
    assert run["env"]["PROBECTL_BOARD"] == "nrf52833-3"
    assert run["held"] == ["port/swd4.0"]
    assert one.bench.status() == []
    assert len(cargo.calls()) == 1
    assert holders[0]["purpose"] == "edeploy monitor blinky --spec nrf52833"


def test_a_named_board(project: Path, cargo: Cargo, one: FakeBench) -> None:
    one.board("nrf52833-4", CHIP, at=("swd4", 1), labels=LABEL)
    assert main(["monitor", "--spec", "nrf52833", "--board", "nrf52833-4"]) == 0
    assert one.runs()[0]["env"]["PROBECTL_BOARD"] == "nrf52833-4"


def test_a_board_in_use(project: Path, cargo: Cargo, one: FakeBench, capfd: pytest.CaptureFixture[str]) -> None:
    with one.bench.lease_board("nrf52833-3", holder_info(project="example", purpose="hw tests")):
        assert main(["monitor", "--spec", "nrf52833"]) == 75
    err = capfd.readouterr().err
    assert "edeploy: board nrf52833-3 (swd4.0) is in use by pid" in err
    assert err.endswith(". Pass --wait to wait\n")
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
    assert main(["monitor", "--spec", "nrf52833", "--wait"]) == 0
    assert "purpose hw tests" in capfd.readouterr().err
    assert len(one.runs()) == 1


def test_under_a_caller_lease(
    project: Path, cargo: Cargo, one: FakeBench, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PROBECTL_PORT", "swd4.0")
    monkeypatch.setenv("PROBECTL_BOARD", "nrf52833-3")
    monkeypatch.setenv("PROBE_RS_PROBE", SELECTOR)
    assert main(["monitor", "--spec", "nrf52833"]) == 0
    assert "Board nrf52833-3, under the caller's lease" in capfd.readouterr().err
    [run] = one.runs()
    assert run["argv"][0] == "attach"
    assert run["held"] == []
    assert SELECTOR in run["argv"]
    assert main(["monitor", "--spec", "nrf52833", "--board", "other"]) == 1
    assert "running under a lease of board nrf52833-3, not other" in capfd.readouterr().err


def test_a_failing_attach(
    project: Path, cargo: Cargo, bench: FakeBench, no_terminal: None, capfd: pytest.CaptureFixture[str]
) -> None:
    bench.probe("swd4", "SER4")
    bench.board("nrf52833-3", CHIP, at=("swd4", 0), labels=LABEL, attach_error="Error: no ack")
    assert main(["monitor", "--spec", "nrf52833"]) == 1
    assert capfd.readouterr().err.endswith("Error: no ack\nedeploy: probe-rs attach failed (exit status 1)\n")
    assert bench.bench.status() == []


def test_a_failing_build_takes_no_lease(project: Path, cargo: Cargo, one: FakeBench) -> None:
    cargo.set(exit=101)
    assert main(["monitor", "--spec", "nrf52833"]) == 1
    assert one.runs() == []


def test_no_project_name(project: Path, cargo: Cargo, one: FakeBench, capfd: pytest.CaptureFixture[str]) -> None:
    (project / "Cargo.toml").write_text('[package]\nname = "blinky"\n\n[package.metadata.edeploy]\nspecs = "specs"\n')
    assert main(["monitor", "--spec", "nrf52833"]) == 1
    assert "no probectl project here" in capfd.readouterr().err
    assert cargo.calls() == []


def test_a_spec_without_a_chip(project: Path, cargo: Cargo, one: FakeBench, capfd: pytest.CaptureFixture[str]) -> None:
    (project / "specs" / "bare.yaml").write_text("rust:\n  target: thumbv7em-none-eabihf\n")
    assert main(["monitor", "--spec", "bare"]) == 1
    assert "probe.chip" in capfd.readouterr().err
    assert cargo.calls() == []


def test_ctrl_c(project: Path, cargo: Cargo, bench: FakeBench, no_terminal: None) -> None:
    bench.probe("swd4", "SER4")
    bench.board("nrf52833-3", CHIP, at=("swd4", 0), labels=LABEL, logs=["INFO  on"], interrupt=True)
    assert main(["monitor", "--spec", "nrf52833"]) == 0
    assert bench.bench.status() == []


def test_monitor_a_build(project: Path, cargo: Cargo, one: FakeBench, monkeypatch: pytest.MonkeyPatch) -> None:
    write_settings(project, '\n[package.metadata.edeploy.builds.wrist]\nspec = "nrf52833"\nfeatures = ["epd"]\n')
    holders = []
    real = edeploy.boards.leased

    def spy(bench: object, board: object, holder: dict[str, object], **kw: object) -> object:
        holders.append(holder)
        return real(bench, board, holder, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(edeploy.boards, "leased", spy)
    assert main(["monitor", "wrist"]) == 0
    argv = cargo.calls()[0]["argv"]
    assert argv[argv.index("--features") + 1] == "nrf52833,epd"
    [run] = one.runs()
    assert run["argv"][0] == "attach"
    assert holders[0]["purpose"] == "edeploy monitor wrist (blinky, --spec nrf52833)"
