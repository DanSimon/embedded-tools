"""A build plan: what one cargo build for a board spec is (its target, features, profile and environment), as data a
caller can add to before building."""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import boardspec
from edeploy.errors import EdeployError

TARGET = "rust.target"
"""The spec fact naming the Rust target triple the firmware builds for."""

FEATURES = "rust.features"
"""The spec fact listing the cargo features the build turns on, comma-separated."""

CHIP = "probe.chip"
"""The spec fact naming the chip for probe-rs (`--chip`), which a chosen board's recorded chip must also be."""

DEFAULT_PROFILE = "release"


def split_features(text: str) -> list[str]:
    """The features in `text`, separated by commas or spaces as cargo takes them."""
    return [f for f in text.replace(",", " ").split() if f]


def fact(spec: boardspec.Spec, path: str) -> str:
    """The fact at `path` in `spec`; missing, an error naming the fact, the spec's file and the facts nearby."""
    try:
        return spec[path]
    except boardspec.MissingFact as e:
        raise EdeployError(f"{spec.path}: {e}") from None


@dataclass
class BuildPlan:
    """One cargo build for `spec`, run in `root`. `features` are exactly the features turned on (the manifest's
    defaults are always off); `env` is what edeploy sets on top of the inherited environment. `chip` is the spec's
    `probe.chip`, or None if it has none (only a build needs no chip)."""

    spec: boardspec.Spec
    root: Path
    target: str
    chip: str | None
    features: list[str] = field(default_factory=list)
    profile: str = DEFAULT_PROFILE
    package: str | None = None
    bin: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    cargo_args: list[str] = field(default_factory=list)
    """Further arguments for `cargo build`, after edeploy's own."""
    build: str | None = None
    """The name of the project's build this plan is for, or None."""
    tags: list[str] = field(default_factory=list)
    """The tags a board must have to be flashed with this plan."""
    post_build: list[str] = field(default_factory=list)
    """The command run on the built ELF (its path appended), or empty for none."""

    @classmethod
    def from_spec(
        cls,
        spec: boardspec.Spec,
        root: str | os.PathLike[str],
        *,
        features: Iterable[str] = (),
        profile: str | None = None,
        package: str | None = None,
        bin: str | None = None,
    ) -> BuildPlan:
        """The plan for `spec`: its `rust.target`, then its `rust.features` followed by `features`, without
        repeats."""
        wanted = split_features(spec.get(FEATURES) or "")
        for text in features:
            wanted.extend(split_features(text))
        return cls(
            spec=spec,
            root=Path(root).resolve(),
            target=fact(spec, TARGET),
            chip=spec.get(CHIP) or None,
            features=list(dict.fromkeys(wanted)),
            profile=profile or DEFAULT_PROFILE,
            package=package,
            bin=bin,
            env={boardspec.BOARD_VAR: spec.name, boardspec.DIR_VAR: str(spec.path.parent.resolve())},
        )

    def require_chip(self) -> str:
        """The spec's `probe.chip`, which flashing needs; missing, the error naming it."""
        return self.chip if self.chip is not None else fact(self.spec, CHIP)

    def command(self) -> list[str]:
        """The `cargo build` command line."""
        argv = ["cargo", "build", "--target", self.target, "--no-default-features"]
        if self.features:
            argv += ["--features", ",".join(self.features)]
        argv += ["--profile", self.profile]
        if self.package:
            argv += ["--package", self.package]
        if self.bin:
            argv += ["--bin", self.bin]
        return [*argv, "--message-format=json-render-diagnostics", *self.cargo_args]
