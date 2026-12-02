"""The cargo build, against a fake cargo: what it is run with, the ELF path taken from its messages, and the
post-build command run on that ELF."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardspec import Spec
from edeploy import BuildPlan, EdeployError, Project, build
from edeploy_fixtures import *  # noqa: F403
from edeploy_fixtures import Cargo, PostBuild, write_settings


def plan(project: Path, **options: str) -> BuildPlan:
    return BuildPlan.from_spec(Spec.load(project / "specs", "nrf52833"), project, **options)


def test_one_bin(project: Path, cargo: Cargo, capsys: pytest.CaptureFixture[str]) -> None:
    cargo.set(bins=["blinky"], libs=["boardspec"])
    elf = build(plan(project))
    assert elf == project / "target" / "thumbv7em-none-eabihf" / "release" / "blinky"
    [call] = cargo.calls()
    assert call["argv"] == plan(project).command()[1:]
    assert call["cwd"] == str(project)
    assert call["env"] == {"BOARDSPEC_BOARD": "nrf52833", "BOARDSPEC_DIR": str(project / "specs")}
    assert capsys.readouterr().err.startswith(
        f"+ BOARDSPEC_BOARD=nrf52833 BOARDSPEC_DIR={project / 'specs'} cargo build --target thumbv7em-none-eabihf "
    )


def test_run_from_a_subdirectory_cargo_runs_in_the_root(
    project: Path, cargo: Cargo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (project / "src").mkdir()
    monkeypatch.chdir(project / "src")
    build(plan(project))
    assert cargo.calls()[0]["cwd"] == str(project)
    assert capsys.readouterr().err.rstrip().endswith(f"  (in {project})")


def test_no_echo(project: Path, cargo: Cargo, capsys: pytest.CaptureFixture[str]) -> None:
    build(plan(project), echo=None)
    assert capsys.readouterr().err == ""


def test_several_bins_need_one_named(project: Path, cargo: Cargo) -> None:
    cargo.set(bins=["blinky", "probe-test"])
    with pytest.raises(EdeployError, match=r"several bins \(blinky, probe-test\): name one with --bin"):
        build(plan(project))
    assert build(plan(project, bin="probe-test")).name == "probe-test"


def test_no_bin(project: Path, cargo: Cargo) -> None:
    cargo.set(libs=["blinky"])
    with pytest.raises(EdeployError, match="the build made no bin"):
        build(plan(project))


def test_a_failing_build(project: Path, cargo: Cargo, capfd: pytest.CaptureFixture[str]) -> None:
    cargo.set(stderr="error[E0425]: cannot find value `led`\n", exit=101)
    with pytest.raises(EdeployError, match=r"cargo build failed \(exit status 101\)"):
        build(plan(project))
    assert "error[E0425]: cannot find value `led`" in capfd.readouterr().err


def test_text_on_stdout_that_isnt_a_message_goes_to_stderr(
    project: Path, cargo: Cargo, capsys: pytest.CaptureFixture[str]
) -> None:
    cargo.set(bins=["blinky"], stdout="not json\n{broken\n")
    build(plan(project))
    out = capsys.readouterr()
    assert out.out == ""
    assert "not json\n{broken\n" in out.err


def test_no_cargo(project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    with pytest.raises(EdeployError, match=r"cargo isn't installed \(not found on PATH\)"):
        build(plan(project))


WRIST = """
[package.metadata.edeploy.builds.wrist]
spec = "nrf52833"
package = "app"
features = ["epd"]
env = { BOOT_CONFIG = "single" }
"""


def elf(project: Path, name: str = "blinky") -> Path:
    return project / "target" / "thumbv7em-none-eabihf" / "release" / name


def test_post_build_gets_the_elf_and_the_build(
    project: Path, cargo: Cargo, post_build: PostBuild, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_settings(project, post_build.setting() + WRIST)
    (project / "src").mkdir()
    monkeypatch.chdir(project / "src")
    assert build(Project.find().plan("wrist")) == elf(project)
    [call] = post_build.calls()
    assert call["argv"] == [str(elf(project))]
    assert call["cwd"] == str(project)
    assert call["env"] == {
        "EDEPLOY_BUILD": "wrist",
        "EDEPLOY_PACKAGE": "app",
        "EDEPLOY_BIN": "blinky",
        "EDEPLOY_FEATURES": "nrf52833,epd",
        "BOOT_CONFIG": "single",
        "BOARDSPEC_BOARD": "nrf52833",
        "BOARDSPEC_DIR": str(project / "specs"),
    }
    assert cargo.calls()[0]["argv"][cargo.calls()[0]["argv"].index("--package") + 1] == "app"


def test_post_build_without_a_build(
    project: Path, cargo: Cargo, post_build: PostBuild, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDEPLOY_BUILD", "stale")
    write_settings(project, post_build.setting())
    build(Project.find().plan(spec="nrf52833"))
    [call] = post_build.calls()
    assert "EDEPLOY_BUILD" not in call["env"]
    assert call["env"]["EDEPLOY_PACKAGE"] == "blinky"
    assert "BOOT_CONFIG" not in call["env"]


def test_the_package_from_the_manifest_cargo_reports(project: Path, cargo: Cargo, post_build: PostBuild) -> None:
    (project / "fw").mkdir()
    (project / "fw" / "Cargo.toml").write_text('[package]\nname = "fw-app"\n')
    cargo.set(bins=["blinky"], manifest="fw/Cargo.toml")
    write_settings(project, post_build.setting())
    build(Project.find().plan(spec="nrf52833"))
    assert post_build.calls()[0]["env"]["EDEPLOY_PACKAGE"] == "fw-app"


def test_post_build_output_goes_to_stderr(
    project: Path, cargo: Cargo, post_build: PostBuild, capfd: pytest.CaptureFixture[str]
) -> None:
    write_settings(project, post_build.setting())
    build(Project.find().plan(spec="nrf52833"))
    out = capfd.readouterr()
    assert out.out == ""
    assert "post-build ran\n" in out.err
    assert f"EDEPLOY_FEATURES=nrf52833 {post_build.command[0]} {post_build.command[1]} {elf(project)}\n" in out.err


def test_a_failing_post_build(
    project: Path, cargo: Cargo, post_build: PostBuild, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_POST_BUILD_EXIT", "3")
    write_settings(project, post_build.setting())
    with pytest.raises(EdeployError) as e:
        build(Project.find().plan(spec="nrf52833"))
    assert str(e.value).startswith("post-build step failed (exit status 3): ")
    assert str(e.value).endswith(f"fake_post_build.py {elf(project)}")


def test_no_post_build_after_a_failing_cargo(project: Path, cargo: Cargo, post_build: PostBuild) -> None:
    cargo.set(exit=101)
    write_settings(project, post_build.setting())
    with pytest.raises(EdeployError, match="cargo build failed"):
        build(Project.find().plan(spec="nrf52833"))
    assert post_build.calls() == []


def test_a_missing_post_build_command(project: Path, cargo: Cargo) -> None:
    write_settings(project, 'post-build = ["no-such-signer"]\n')
    with pytest.raises(EdeployError, match=r"no-such-signer isn't installed"):
        build(Project.find().plan(spec="nrf52833"))
