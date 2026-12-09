"""The build plan: the cargo command and environment edeploy makes from a spec's facts, and from a project's named
build merged with a caller's options."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardspec import Spec
from edeploy import BuildPlan, EdeployError, Project
from edeploy_fixtures import *  # noqa: F403
from edeploy_fixtures import write_settings


def spec(tmp_path: Path, text: str, name: str = "board") -> Spec:
    (tmp_path / "specs").mkdir(exist_ok=True)
    file = tmp_path / "specs" / f"{name}.yaml"
    file.write_text(text)
    return Spec.load_file(file)


def test_the_command_and_environment(project: Path) -> None:
    plan = BuildPlan.from_spec(Spec.load(project / "specs", "nrf52833"), project)
    assert plan.command() == [
        "cargo",
        "build",
        "--target",
        "thumbv7em-none-eabihf",
        "--no-default-features",
        "--features",
        "nrf52833",
        "--profile",
        "release",
        "--message-format=json-render-diagnostics",
    ]
    assert plan.env == {"BOARDSPEC_BOARD": "nrf52833", "BOARDSPEC_DIR": str(project / "specs")}
    assert plan.root == project
    assert plan.require_chip() == "nRF52833_xxAA"


def test_package_bin_profile_and_extra_arguments(project: Path) -> None:
    plan = BuildPlan.from_spec(
        Spec.load(project / "specs", "nrf52833"), project, profile="dev", package="fw", bin="blink"
    )
    plan.cargo_args.append("--locked")
    assert plan.command()[7:] == [
        "--profile",
        "dev",
        "--package",
        "fw",
        "--bin",
        "blink",
        "--message-format=json-render-diagnostics",
        "--locked",
    ]


def test_feature_order_spec_first_then_options_without_repeats(tmp_path: Path) -> None:
    s = spec(tmp_path, "rust:\n  target: t\n  features: chip-a, rtt\n")
    plan = BuildPlan.from_spec(s, tmp_path, features=["log,rtt", "extra other"])
    assert plan.features == ["chip-a", "rtt", "log", "extra", "other"]
    assert "--features" in plan.command()
    assert plan.command()[plan.command().index("--features") + 1] == "chip-a,rtt,log,extra,other"


def test_no_features_passes_none(tmp_path: Path) -> None:
    plan = BuildPlan.from_spec(spec(tmp_path, "rust:\n  target: t\n"), tmp_path)
    assert plan.features == []
    assert "--features" not in plan.command()
    assert "--no-default-features" in plan.command()


def test_a_missing_target_names_the_fact_and_the_file(tmp_path: Path) -> None:
    s = spec(tmp_path, "rust:\n  features: x\n  toolchain: nightly\n")
    with pytest.raises(EdeployError) as e:
        BuildPlan.from_spec(s, tmp_path)
    assert str(e.value) == (
        f"{tmp_path / 'specs' / 'board.yaml'}: board has no fact rust.target (nearby: rust.features, rust.toolchain)"
    )


def test_a_build_needs_no_chip_but_flashing_does(tmp_path: Path) -> None:
    s = spec(tmp_path, "rust:\n  target: t\nprobe:\n  speed: 4000\n")
    plan = BuildPlan.from_spec(s, tmp_path)
    assert plan.chip is None
    with pytest.raises(EdeployError, match=r"board has no fact probe\.chip \(nearby: probe\.speed\)"):
        plan.require_chip()


BUILDS = """post-build = ["sign"]

[package.metadata.edeploy.builds.wrist]
spec = "nrf52833"
package = "app"
bin = "app"
features = ["epd", "panel,rtt"]
tags = ["epd"]
cargo-profile = "dev"
env = { BOOT_CONFIG = "single" }

[package.metadata.edeploy.builds.other]
spec = "nrf52840"
"""


@pytest.fixture
def builds(project: Path) -> Project:
    (project / "specs" / "nrf52840.yaml").write_text("rust:\n  target: t\n  features: nrf52840\n")
    write_settings(project, BUILDS)
    return Project.find()


def test_a_build(builds: Project, project: Path) -> None:
    plan = builds.plan("wrist")
    assert (plan.spec.name, plan.build, plan.package, plan.bin, plan.profile) == (
        "nrf52833",
        "wrist",
        "app",
        "app",
        "dev",
    )
    assert plan.features == ["nrf52833", "epd", "panel", "rtt"]
    assert plan.tags == ["epd"]
    assert plan.env == {
        "BOOT_CONFIG": "single",
        "BOARDSPEC_BOARD": "nrf52833",
        "BOARDSPEC_DIR": str(project / "specs"),
    }
    assert plan.post_build == ["sign"]


def test_the_build_spec_beats_the_variable(builds: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARDSPEC_BOARD", "nrf52840")
    assert builds.plan("wrist").spec.name == "nrf52833"


def test_the_same_spec_given_is_fine_another_is_an_error(builds: Project) -> None:
    assert builds.plan("wrist", spec="nrf52833").spec.name == "nrf52833"
    with pytest.raises(EdeployError, match="build wrist is for the spec nrf52833, not nrf52840"):
        builds.plan("wrist", spec="nrf52840")


def test_options_add_features_and_replace_the_rest(builds: Project) -> None:
    plan = builds.plan("wrist", features=["rtt,log"], tags=["clock"], profile="release", package="fw", bin="b")
    assert plan.features == ["nrf52833", "epd", "panel", "rtt", "log"]
    assert plan.tags == ["clock", "epd"]
    assert (plan.profile, plan.package, plan.bin) == ("release", "fw", "b")


def test_a_build_setting_only_its_spec(builds: Project) -> None:
    plan = builds.plan("other")
    assert (plan.features, plan.profile, plan.package, plan.bin) == (["nrf52840"], "release", None, None)


def test_no_build_as_before(builds: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = builds.plan(spec="nrf52833")
    assert (plan.build, plan.features, plan.package, plan.tags) == (None, ["nrf52833"], None, [])
    assert "BOOT_CONFIG" not in plan.env
    assert plan.post_build == ["sign"]
    monkeypatch.setenv("BOARDSPEC_BOARD", "nrf52840")
    assert builds.plan().spec.name == "nrf52840"


def test_no_build_and_no_spec(builds: Project) -> None:
    with pytest.raises(EdeployError, match=r"name a build or a board spec \(--spec\), or set BOARDSPEC_BOARD"):
        builds.plan()


def test_an_unknown_build_lists_the_others(builds: Project, project: Path) -> None:
    with pytest.raises(EdeployError) as e:
        builds.plan("wirst")
    assert str(e.value) == f"no build named wirst in {project / 'Cargo.toml'}; its builds are other, wrist"


def test_an_unknown_build_in_a_project_without_builds(project: Path) -> None:
    with pytest.raises(EdeployError) as e:
        Project.find().plan("wrist")
    assert str(e.value) == f"no build named wrist: {project / 'Cargo.toml'} has no builds"


def test_an_unknown_build_without_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(EdeployError, match=r"no build named wrist: no edeploy settings here \(\[tool.edeploy\]"):
        Project.find().plan("wrist")
