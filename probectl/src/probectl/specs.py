"""Board specs as probectl reads them: where they are, which fit a board's chip, and checking a board's spec.

A spec fits a board when its `probe.chip` is the board's chip, compared case-insensitively.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from boardspec import Spec, SpecError, load_specs, spec_dir
from probectl.errors import BenchError
from probectl.inventory import check_spec as check_spec_name

#: The fact that names a spec's probe-rs chip.
CHIP_FACT = "probe.chip"


@dataclass(frozen=True)
class SpecDir:
    """Where a command looks for specs: `path`, or None with `why` there's none."""

    path: Path | None
    why: str = ""

    @classmethod
    def find(cls, explicit: str | os.PathLike[str] | None = None) -> SpecDir:
        """Return `explicit` (`--spec-dir`) if given, else the directory `$BOARDSPEC_DIR` names."""
        if explicit:
            return cls(Path(explicit))
        try:
            return cls(spec_dir())
        except LookupError as e:
            return cls(None, str(e))


@dataclass(frozen=True)
class Fitting:
    """The specs of a directory that fit a chip, sorted by name, and the files that failed to load."""

    specs: tuple[Spec, ...]
    skipped: tuple[SpecError, ...]


def fits(spec: Spec, chip: str) -> bool:
    """Return whether `spec` names `chip` as its `probe.chip`."""
    named = spec.get(CHIP_FACT)
    return named is not None and named.lower() == chip.lower()


def fitting(directory: Path, chip: str) -> Fitting:
    """Return the specs directly in `directory` that fit `chip`. Raises `BenchError` if it can't read the directory."""
    try:
        loaded = load_specs(directory)
    except SpecError as e:
        raise BenchError(str(e)) from None
    return Fitting(tuple(s for s in loaded.specs if fits(s, chip)), loaded.errors)


def check_spec(name: str, chip: str, where: SpecDir) -> str | None:
    """Check that the spec `name` can be a `chip` board's.

    Returns None when the spec is found and fits, or names no chip, and a warning when it can't be checked (no
    directory, no such spec, or a spec that fails to load). Raises `BenchError` when the name isn't a valid spec name,
    or the spec names another chip.
    """
    check_spec_name(name)
    if where.path is None:
        return f"can't check spec {name}: {where.why}"
    if not (where.path / f"{name}.yaml").is_file():
        return f"no spec {name} in {where.path}: can't check it"
    try:
        spec = Spec.load(where.path, name)
    except SpecError as e:
        return f"can't check spec {name}: {e}"
    named = spec.get(CHIP_FACT)
    if named is not None and not fits(spec, chip):
        raise BenchError(f"spec {name} is for a {named}, not a {chip} ({spec.path})")
    return None
