"""The project edeploy runs in: its root (where its settings are and cargo runs), its specs directory, its named builds
and post-build command, and the merge of a build with a caller's options into a plan."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import boardspec
from edeploy.errors import EdeployError
from edeploy.plan import BuildPlan

SETTINGS = {"pyproject.toml": ("tool", "edeploy"), "Cargo.toml": ("package", "metadata", "edeploy")}
"""The files that may hold edeploy's settings, in the order looked at in each directory, and the table in each."""


def _settings(path: Path) -> dict[str, Any] | None:
    """The edeploy table in `path`, or None if it has none."""
    try:
        data: Any = tomllib.loads(path.read_text())
    except OSError as e:
        raise EdeployError(f"{path}: can't read it: {e.strerror or e}") from e
    except tomllib.TOMLDecodeError as e:
        raise EdeployError(f"{path}: {e}") from e
    *parents, name = SETTINGS[path.name]
    for key in parents:
        data = data.get(key) if isinstance(data, dict) else None
    table = data.get(name) if isinstance(data, dict) else None
    if table is None:
        return None
    if not isinstance(table, dict):
        raise EdeployError(f"{path}: {'.'.join(SETTINGS[path.name])} must be a table")
    return table


@dataclass(frozen=True)
class Build:
    """One named build of a project's settings: its `spec`, the cargo `features` it adds after the spec's, the `tags`
    a board must have to be flashed with it, and the `package`, `bin` and `cargo_profile` it sets (None: not set).
    `env` is set for cargo and the post-build step, with a leading `~` already expanded."""

    name: str
    spec: str
    features: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    package: str | None = None
    bin: str | None = None
    cargo_profile: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Project:
    """Where edeploy runs: the project `root`, the `file` holding its settings (None: it has none, and the root is
    the working directory), its own specs directory (`specs`, absolute, or None), its named `builds` and its
    `post_build` command (None: none)."""

    root: Path
    file: Path | None
    specs: Path | None
    builds: Mapping[str, Build] = field(default_factory=dict)
    post_build: tuple[str, ...] | None = None

    @classmethod
    def find(cls, start: str | os.PathLike[str] | None = None) -> Project:
        """The project for `start` (default the working directory): the nearest directory, from there upwards, with
        a `pyproject.toml` holding `[tool.edeploy]` or a `Cargo.toml` holding `[package.metadata.edeploy]`."""
        here = Path(start if start is not None else Path.cwd()).resolve()
        for directory in (here, *here.parents):
            for filename in SETTINGS:
                file = directory / filename
                if not file.is_file():
                    continue
                table = _settings(file)
                if table is not None:
                    return cls(
                        directory,
                        file,
                        _specs_setting(file, table),
                        _builds_setting(file, table),
                        _post_build_setting(file, table),
                    )
        return cls(here, None, None)

    def spec_dir(self, explicit: str | os.PathLike[str] | None = None) -> Path:
        """The specs directory, absolute: `explicit` (relative to the working directory), else the project's `specs`
        setting, else `$BOARDSPEC_DIR`."""
        if explicit is not None:
            return Path(explicit).resolve()
        if self.specs is not None:
            return self.specs
        try:
            return boardspec.spec_dir()
        except LookupError as e:
            raise EdeployError(
                f"no specs directory: pass --spec-dir, set specs in [tool.edeploy] of a pyproject.toml or "
                f"[package.metadata.edeploy] of a Cargo.toml, or set {boardspec.DIR_VAR} ({e})"
            ) from None

    def load_spec(self, name: str, spec_dir: str | os.PathLike[str] | None = None) -> boardspec.Spec:
        """The spec `name` from `spec_dir(spec_dir)`."""
        try:
            return boardspec.Spec.load(self.spec_dir(spec_dir), name)
        except boardspec.SpecError as e:
            raise EdeployError(str(e)) from None

    def plan(
        self,
        build: str | None = None,
        *,
        spec: str | None = None,
        spec_dir: str | os.PathLike[str] | None = None,
        features: Iterable[str] = (),
        tags: Iterable[str] = (),
        profile: str | None = None,
        package: str | None = None,
        bin: str | None = None,
    ) -> BuildPlan:
        """The plan for the build named `build` (None: none) with a caller's options. The spec is the build's (a
        different `spec` is an error), else `spec`, else `$BOARDSPEC_BOARD`. Features are the spec's, the build's,
        then `features`; tags are the build's and `tags`; `profile`, `package` and `bin` replace the build's. The plan
        runs the project's post-build command."""
        chosen = self._build(build) if build is not None else None
        if chosen is not None:
            if spec is not None and spec != chosen.spec:
                raise EdeployError(f"build {chosen.name} is for the spec {chosen.spec}, not {spec}")
            name = chosen.spec
        else:
            name = spec or os.environ.get(boardspec.BOARD_VAR) or ""
            if not name:
                raise EdeployError(f"name a build or a board spec (--spec), or set {boardspec.BOARD_VAR}")
        plan = BuildPlan.from_spec(
            self.load_spec(name, spec_dir),
            self.root,
            features=[*(chosen.features if chosen else ()), *features],
            profile=profile or (chosen.cargo_profile if chosen else None),
            package=package or (chosen.package if chosen else None),
            bin=bin or (chosen.bin if chosen else None),
        )
        plan.tags = sorted({*(chosen.tags if chosen else ()), *tags})
        if chosen is not None:
            plan.build = chosen.name
            plan.env = {**chosen.env, **plan.env}
        plan.post_build = list(self.post_build or ())
        return plan

    def _build(self, name: str) -> Build:
        try:
            return self.builds[name]
        except KeyError:
            pass
        if self.file is None:
            raise EdeployError(
                f"no build named {name}: no edeploy settings here ([tool.edeploy] in a pyproject.toml or "
                f"[package.metadata.edeploy] in a Cargo.toml)"
            ) from None
        if not self.builds:
            raise EdeployError(f"no build named {name}: {self.file} has no builds") from None
        raise EdeployError(
            f"no build named {name} in {self.file}; its builds are {', '.join(sorted(self.builds))}"
        ) from None


BUILD_KEYS = ("spec", "features", "tags", "package", "bin", "cargo-profile", "env")
"""The keys a build's table may have."""


def _builds_setting(file: Path, table: dict[str, Any]) -> dict[str, Build]:
    value = table.get("builds")
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise EdeployError(f"{file}: builds must be a table of builds")
    return {name: _build_setting(file, name, build) for name, build in value.items()}


def _build_setting(file: Path, name: str, table: Any) -> Build:
    where = f"{file}: build {name}"
    if not isinstance(table, dict):
        raise EdeployError(f"{where} must be a table")
    unknown = sorted(set(table) - set(BUILD_KEYS))
    if unknown:
        raise EdeployError(f"{where}: unknown key {unknown[0]} (a build has {', '.join(BUILD_KEYS)})")
    if "spec" not in table:
        raise EdeployError(f"{where} names no spec")

    def text(key: str) -> str | None:
        value = table.get(key)
        if value is not None and (not isinstance(value, str) or not value):
            raise EdeployError(f"{where}: {key} must be text")
        return value

    features = table.get("features", [])
    if not isinstance(features, list) or not all(isinstance(f, str) for f in features):
        raise EdeployError(f"{where}: features must be a list of text")
    tags = table.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(t, str) and t for t in tags):
        raise EdeployError(f"{where}: tags must be a list of text")
    env = table.get("env", {})
    if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
        raise EdeployError(f"{where}: env must be a table of text")
    for reserved in (boardspec.BOARD_VAR, boardspec.DIR_VAR):
        if reserved in env:
            raise EdeployError(f"{where}: env can't set {reserved}, which edeploy sets from the spec")
    return Build(
        name=name,
        spec=text("spec") or "",
        features=tuple(features),
        tags=tuple(tags),
        package=text("package"),
        bin=text("bin"),
        cargo_profile=text("cargo-profile"),
        env={k: os.path.expanduser(v) if v.startswith("~") else v for k, v in env.items()},
    )


def _post_build_setting(file: Path, table: dict[str, Any]) -> tuple[str, ...] | None:
    value = table.get("post-build")
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(isinstance(a, str) and a for a in value):
        raise EdeployError(f"{file}: post-build must be a command, as a list of text (its arguments)")
    return tuple(value)


def _specs_setting(file: Path, table: dict[str, Any]) -> Path | None:
    value = table.get("specs")
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise EdeployError(f"{file}: specs must be a directory's path, as text")
    return (file.parent / value).resolve()
