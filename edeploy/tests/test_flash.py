"""The probe-rs commands edeploy runs (`download`, `run` and `attach`), against probectl's fake probe-rs."""

from __future__ import annotations

from pathlib import Path

import pytest

from edeploy import EdeployError, attach, flash, run
from edeploy.probe_rs import attach_command, download_command, exe, run_command
from edeploy_fixtures import *  # noqa: F403
from edeploy_fixtures import FakeBench

CHIP = "nRF52833_xxAA"
SELECTOR = "1209:0001-0:SER4"


def test_the_command_lines() -> None:
    assert download_command("fw.elf", CHIP, SELECTOR) == [
        exe(),
        "download",
        "--chip",
        CHIP,
        "--probe",
        SELECTOR,
        "--non-interactive",
        "--reset",
        "fw.elf",
    ]
    assert download_command("fw.elf", CHIP, SELECTOR, reset=False, allow_erase_all=True)[-2:] == [
        "--allow-erase-all",
        "fw.elf",
    ]
    assert run_command("fw.elf", CHIP, SELECTOR) == [
        exe(),
        "run",
        "--chip",
        CHIP,
        "--probe",
        SELECTOR,
        "--non-interactive",
        "fw.elf",
    ]
    assert run_command("fw.elf", CHIP, SELECTOR, allow_erase_all=True)[-2] == "--allow-erase-all"
    assert attach_command("fw.elf", CHIP, SELECTOR) == [
        exe(),
        "attach",
        "--chip",
        CHIP,
        "--probe",
        SELECTOR,
        "--non-interactive",
        "fw.elf",
    ]


@pytest.fixture
def board(bench: FakeBench) -> FakeBench:
    bench.probe("swd4", "SER4")
    bench.board("a", CHIP, at=("swd4", 0), logs=["INFO  on", "INFO  off"])
    return bench


def test_run_shows_the_logs(board: FakeBench, capfd: pytest.CaptureFixture[str]) -> None:
    lines: list[str] = []
    run(Path("fw.elf"), CHIP, SELECTOR, env={"PROBECTL_BOARD": "a"}, echo=lines.append)
    assert capfd.readouterr().out == "INFO  on\nINFO  off\n"
    [call] = board.runs()
    assert call["argv"] == run_command("fw.elf", CHIP, SELECTOR)[1:]
    assert call["env"]["PROBECTL_BOARD"] == "a"
    assert lines == [f"+ {exe()} run --chip {CHIP} --probe {SELECTOR} --non-interactive fw.elf"]


def test_a_locked_chip(bench: FakeBench, capfd: pytest.CaptureFixture[str]) -> None:
    bench.probe("swd4", "SER4")
    bench.board("a", CHIP, at=("swd4", 0), locked=True)
    with pytest.raises(EdeployError, match=r"probe-rs download failed \(exit status 1\)"):
        flash("fw.elf", CHIP, SELECTOR, echo=None)
    assert "erase_all" in capfd.readouterr().err
    flash("fw.elf", CHIP, SELECTOR, allow_erase_all=True, echo=None)


def test_a_failing_run(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4")
    bench.board("a", CHIP, at=("swd4", 0), flash_error="Error: flashing failed")
    with pytest.raises(EdeployError, match=r"probe-rs run failed \(exit status 1\)"):
        run("fw.elf", CHIP, SELECTOR, echo=None)


def test_ctrl_c_ends_monitoring(bench: FakeBench, capfd: pytest.CaptureFixture[str]) -> None:
    bench.probe("swd4", "SER4")
    bench.board("a", CHIP, at=("swd4", 0), logs=["INFO  on"], interrupt=True)
    run("fw.elf", CHIP, SELECTOR, echo=None)
    assert capfd.readouterr().out == "INFO  on\n"


def test_ctrl_c_while_flashing_is_raised_once_probe_rs_has_exited(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4")
    bench.board("a", CHIP, at=("swd4", 0), interrupt=True)
    with pytest.raises(KeyboardInterrupt):
        flash("fw.elf", CHIP, SELECTOR, echo=None)
    assert len(bench.runs()) == 1


def test_attach_shows_the_logs_without_flashing(board: FakeBench, capfd: pytest.CaptureFixture[str]) -> None:
    attach(Path("fw.elf"), CHIP, SELECTOR, env={"PROBECTL_BOARD": "a"}, echo=None)
    out = capfd.readouterr()
    assert out.out == "INFO  on\nINFO  off\n"
    assert "Programming" not in out.err
    [call] = board.runs()
    assert call["argv"] == attach_command("fw.elf", CHIP, SELECTOR)[1:]
    assert call["env"]["PROBECTL_BOARD"] == "a"


def test_a_failing_attach(bench: FakeBench, capfd: pytest.CaptureFixture[str]) -> None:
    bench.probe("swd4", "SER4")
    bench.board("a", CHIP, at=("swd4", 0), attach_error="Error: no RTT control block")
    with pytest.raises(EdeployError, match=r"probe-rs attach failed \(exit status 1\)"):
        attach("fw.elf", CHIP, SELECTOR, echo=None)
    assert "no RTT control block" in capfd.readouterr().err


def test_ctrl_c_ends_attach(bench: FakeBench, capfd: pytest.CaptureFixture[str]) -> None:
    bench.probe("swd4", "SER4")
    bench.board("a", CHIP, at=("swd4", 0), logs=["INFO  on"], interrupt=True)
    attach("fw.elf", CHIP, SELECTOR, echo=None)
    assert capfd.readouterr().out == "INFO  on\n"
