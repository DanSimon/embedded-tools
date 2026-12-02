"""The `edeploy` command, end to end against the fake cargo."""

from __future__ import annotations

from pathlib import Path

import pytest

from edeploy.cli import main
from edeploy_fixtures import *  # noqa: F403
from edeploy_fixtures import Cargo, write_settings


def test_build_prints_the_elf(project: Path, cargo: Cargo, capfd: pytest.CaptureFixture[str]) -> None:
    assert main(["build", "--spec", "nrf52833"]) == 0
    out = capfd.readouterr()
    assert out.out == f"{project / 'target' / 'thumbv7em-none-eabihf' / 'release' / 'blinky'}\n"
    assert "+ BOARDSPEC_BOARD=nrf52833" in out.err


def test_build_options_reach_cargo(project: Path, cargo: Cargo) -> None:
    cargo.set(bins=["a", "b"])
    args = ["build", "--spec", "nrf52833", "-p", "fw", "--bin", "b", "--features", "x", "--features", "y,z"]
    assert main([*args, "--profile", "dev"]) == 0
    argv = cargo.calls()[0]["argv"]
    assert argv[argv.index("--features") + 1] == "nrf52833,x,y,z"
    assert argv[argv.index("--profile") + 1] == "dev"
    assert argv[argv.index("--package") + 1] == "fw"
    assert argv[argv.index("--bin") + 1] == "b"


def test_the_spec_from_the_variable(project: Path, cargo: Cargo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARDSPEC_BOARD", "nrf52833")
    assert main(["build"]) == 0
    assert cargo.calls()[0]["env"]["BOARDSPEC_BOARD"] == "nrf52833"


def test_spec_dir(project: Path, cargo: Cargo, tmp_path: Path) -> None:
    (tmp_path / "mine").mkdir()
    (tmp_path / "mine" / "nrf52833.yaml").write_text("rust:\n  target: riscv32imc-unknown-none-elf\n")
    assert main(["build", "--spec", "nrf52833", "--spec-dir", str(tmp_path / "mine")]) == 0
    [call] = cargo.calls()
    assert call["env"]["BOARDSPEC_DIR"] == str(tmp_path / "mine")
    assert call["argv"][2] == "riscv32imc-unknown-none-elf"


def test_no_spec_named(project: Path, cargo: Cargo, capfd: pytest.CaptureFixture[str]) -> None:
    assert main(["build"]) == 2
    assert "name a build (NAME) or a board spec (--spec), or set BOARDSPEC_BOARD" in capfd.readouterr().err
    assert cargo.calls() == []


def test_an_unknown_spec(project: Path, cargo: Cargo, capfd: pytest.CaptureFixture[str]) -> None:
    assert main(["build", "--spec", "nrf9999"]) == 1
    assert capfd.readouterr().err == f"edeploy: {project / 'specs' / 'nrf9999.yaml'}: no such spec\n"
    assert cargo.calls() == []


def test_a_failing_build(project: Path, cargo: Cargo, capfd: pytest.CaptureFixture[str]) -> None:
    cargo.set(exit=101)
    assert main(["build", "--spec", "nrf52833"]) == 1
    out = capfd.readouterr()
    assert out.out == ""
    assert out.err.endswith("edeploy: cargo build failed (exit status 101)\n")


def test_build_a_named_build(project: Path, cargo: Cargo, capfd: pytest.CaptureFixture[str]) -> None:
    cargo.set(bins=["a", "b"])
    write_settings(project, '\n[package.metadata.edeploy.builds.wrist]\nspec = "nrf52833"\nbin = "b"\n')
    assert main(["build", "wrist", "--features", "x"]) == 0
    out = capfd.readouterr()
    assert out.out == f"{project / 'target' / 'thumbv7em-none-eabihf' / 'release' / 'b'}\n"
    argv = cargo.calls()[0]["argv"]
    assert argv[argv.index("--features") + 1] == "nrf52833,x"
    assert argv[argv.index("--bin") + 1] == "b"


def test_an_unknown_build(project: Path, cargo: Cargo, capfd: pytest.CaptureFixture[str]) -> None:
    assert main(["build", "wrist"]) == 1
    assert capfd.readouterr().err == f"edeploy: no build named wrist: {project / 'Cargo.toml'} has no builds\n"
    assert cargo.calls() == []
