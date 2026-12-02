"""The project root and its settings: where edeploy finds them, the specs directory's order, the project name, its
builds and its post-build command."""

from __future__ import annotations

from pathlib import Path

import pytest

from edeploy import Build, EdeployError, Project
from edeploy_fixtures import *  # noqa: F403
from edeploy_fixtures import write_settings


def test_settings_in_a_cargo_toml(project: Path) -> None:
    found = Project.find()
    assert found.root == project
    assert found.file == project / "Cargo.toml"
    assert found.specs == project / "specs"
    assert found.name == "blinky"


def test_settings_in_a_pyproject_toml(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[tool.edeploy]\nspecs = "boards"\n\n[tool.probectl]\nproject = "fw"\n')
    found = Project.find(tmp_path)
    assert (found.root, found.specs, found.name) == (tmp_path, tmp_path / "boards", "fw")


def test_found_from_a_subdirectory_and_specs_resolve_against_the_root(project: Path) -> None:
    (project / "src").mkdir()
    found = Project.find(project / "src")
    assert found.root == project
    assert found.spec_dir() == project / "specs"


def test_the_nearest_table_wins(project: Path) -> None:
    inner = project / "inner"
    inner.mkdir()
    (inner / "pyproject.toml").write_text('[tool.edeploy]\nspecs = "own"\n')
    found = Project.find(inner)
    assert (found.root, found.specs) == (inner, inner / "own")


def test_a_file_without_the_table_is_passed_over(project: Path) -> None:
    inner = project / "inner"
    inner.mkdir()
    (inner / "pyproject.toml").write_text('[project]\nname = "x"\n')
    (inner / "Cargo.toml").write_text('[package]\nname = "x"\n')
    assert Project.find(inner).root == project


def test_pyproject_before_cargo_toml_in_one_directory(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[tool.edeploy]\nspecs = "py"\n')
    (tmp_path / "Cargo.toml").write_text('[package.metadata.edeploy]\nspecs = "rs"\n')
    found = Project.find(tmp_path)
    assert (found.file, found.specs) == (tmp_path / "pyproject.toml", tmp_path / "py")


def test_an_empty_table_makes_a_root_without_specs(tmp_path: Path) -> None:
    inner = tmp_path / "a" / "b"
    inner.mkdir(parents=True)
    (tmp_path / "a" / "pyproject.toml").write_text("[tool.edeploy]\n")
    found = Project.find(inner)
    assert (found.root, found.specs) == (tmp_path / "a", None)


def test_no_table_makes_the_working_directory_the_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    found = Project.find()
    assert (found.root, found.file, found.specs, found.name) == (tmp_path, None, None, None)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[package.metadata]\nedeploy = 3\n", "package.metadata.edeploy must be a table"),
        ("[package.metadata.edeploy]\nspecs = 3\n", "specs must be a directory's path"),
        ("[package.metadata.edeploy]\nspecs = ''\n", "specs must be a directory's path"),
        ("[package\n", "Cargo.toml: "),
    ],
)
def test_bad_settings(tmp_path: Path, text: str, message: str) -> None:
    (tmp_path / "Cargo.toml").write_text(text)
    with pytest.raises(EdeployError, match=message):
        Project.find(tmp_path)


def test_spec_dir_flag_beats_the_setting(project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARDSPEC_DIR", str(tmp_path / "machine"))
    assert Project.find().spec_dir("other") == project / "other"


def test_the_setting_beats_the_variable(project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARDSPEC_DIR", str(tmp_path / "machine"))
    assert Project.find().spec_dir() == project / "specs"


def test_the_variable_without_a_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOARDSPEC_DIR", str(tmp_path / "machine"))
    assert Project.find().spec_dir() == tmp_path / "machine"


@pytest.mark.parametrize("value", [None, "relative/specs"])
def test_no_specs_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    monkeypatch.chdir(tmp_path)
    if value is not None:
        monkeypatch.setenv("BOARDSPEC_DIR", value)
    with pytest.raises(EdeployError, match=r"no specs directory: pass --spec-dir, set specs in \[tool.edeploy\]"):
        Project.find().spec_dir()


def test_the_project_name_from_the_variable(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROBECTL_PROJECT", "other")
    assert Project.find().name == "other"


def test_the_project_name_from_a_file_above_the_root(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[tool.probectl]\nproject = "outer"\n')
    (tmp_path / "fw").mkdir()
    (tmp_path / "fw" / "Cargo.toml").write_text('[package.metadata.edeploy]\nspecs = "specs"\n')
    found = Project.find(tmp_path / "fw")
    assert (found.root, found.name) == (tmp_path / "fw", "outer")


def test_load_spec(project: Path) -> None:
    spec = Project.find().load_spec("nrf52833")
    assert (spec.name, spec.path) == ("nrf52833", project / "specs" / "nrf52833.yaml")


def test_load_a_missing_spec(project: Path) -> None:
    with pytest.raises(EdeployError, match=r"specs/nrf9999\.yaml: no such spec"):
        Project.find().load_spec("nrf9999")


WRIST = """
[tool.edeploy.builds.wrist]
spec = "nrf52833"
package = "app"
bin = "app"
features = ["epd", "panel,bootloader"]
cargo-profile = "dev"
env = { BOOT_CONFIG = "single", BOOT_PUBKEY = "~/keys/dev.pub", OTHER = "$HOME/x" }
"""


def test_builds_in_a_pyproject_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "pyproject.toml").write_text(f'[tool.edeploy]\npost-build = ["uv", "run", "post.py"]\n{WRIST}')
    found = Project.find(tmp_path)
    assert found.builds == {
        "wrist": Build(
            name="wrist",
            spec="nrf52833",
            features=("epd", "panel,bootloader"),
            package="app",
            bin="app",
            cargo_profile="dev",
            env={"BOOT_CONFIG": "single", "BOOT_PUBKEY": f"{tmp_path}/home/keys/dev.pub", "OTHER": "$HOME/x"},
        )
    }
    assert found.post_build == ("uv", "run", "post.py")


def test_builds_in_a_cargo_toml(project: Path) -> None:
    write_settings(project, '\n[package.metadata.edeploy.builds.plain]\nspec = "nrf52833"\n')
    found = Project.find()
    assert found.builds == {"plain": Build(name="plain", spec="nrf52833")}
    assert found.post_build is None


def test_no_builds(project: Path) -> None:
    found = Project.find()
    assert (found.builds, found.post_build) == ({}, None)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("builds = 3\n", "builds must be a table of builds"),
        ("builds = { a = 3 }\n", "build a must be a table"),
        ("[package.metadata.edeploy.builds.a]\npackage = 'x'\n", "build a names no spec"),
        ("[package.metadata.edeploy.builds.a]\nspec = 'x'\nfeature = ['y']\n", "build a: unknown key feature"),
        ("[package.metadata.edeploy.builds.a]\nspec = 3\n", "build a: spec must be text"),
        ("[package.metadata.edeploy.builds.a]\nspec = 'x'\nbin = ''\n", "build a: bin must be text"),
        ("[package.metadata.edeploy.builds.a]\nspec = 'x'\npackage = 1\n", "build a: package must be text"),
        ("[package.metadata.edeploy.builds.a]\nspec = 'x'\ncargo-profile = 1\n", "cargo-profile must be text"),
        ("[package.metadata.edeploy.builds.a]\nspec = 'x'\nfeatures = 'y'\n", "features must be a list of text"),
        ("[package.metadata.edeploy.builds.a]\nspec = 'x'\nfeatures = [1]\n", "features must be a list of text"),
        ("[package.metadata.edeploy.builds.a]\nspec = 'x'\nenv = ['y']\n", "env must be a table of text"),
        ("[package.metadata.edeploy.builds.a]\nspec = 'x'\nenv = { A = 1 }\n", "env must be a table of text"),
        (
            "[package.metadata.edeploy.builds.a]\nspec = 'x'\nenv = { BOARDSPEC_BOARD = 'y' }\n",
            "build a: env can't set BOARDSPEC_BOARD",
        ),
        (
            "[package.metadata.edeploy.builds.a]\nspec = 'x'\nenv = { BOARDSPEC_DIR = 'y' }\n",
            "build a: env can't set BOARDSPEC_DIR",
        ),
        ("post-build = 'make sign'\n", "post-build must be a command, as a list of text"),
        ("post-build = []\n", "post-build must be a command"),
        ("post-build = ['a', 2]\n", "post-build must be a command"),
    ],
)
def test_bad_builds(project: Path, text: str, message: str) -> None:
    write_settings(project, text)
    with pytest.raises(EdeployError, match=message) as e:
        Project.find()
    assert str(e.value).startswith(f"{project / 'Cargo.toml'}: ")
