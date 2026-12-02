"""Working out which rigs each test uses, which rigs a suite knows and a run selects, and the order tests run in."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import pytest

from pytest_hwi._state import RIGS_ATTR
from pytest_hwi.rig import registered_rigs

#: A test's rig set, cached on the item.
RIGSET_KEY = pytest.StashKey[frozenset[str]]()


def item_rigs(item: pytest.Item) -> frozenset[str]:
    """Return the names of the rigs `item` uses, from its fixture closure and parametrization."""
    cached = item.stash.get(RIGSET_KEY, None)
    if cached is not None:
        return cached
    rigs: set[str] = set()
    info = getattr(item, "_fixtureinfo", None)
    if info is not None:
        callspec = getattr(item, "callspec", None)
        params: dict[str, Any] = callspec.params if callspec is not None else {}
        for argname in info.names_closure:
            # The last definition wins; walk back only through overrides that request the fixture they override.
            for fixturedef in reversed(info.name2fixturedefs.get(argname, ())):
                provided = getattr(fixturedef.func, RIGS_ATTR, None)
                if provided is not None:
                    if len(provided) == 1:
                        rigs.add(provided[0].name)
                    elif argname in params:
                        rigs.add(str(params[argname]))
                    else:
                        rigs.update(rig.name for rig in provided)
                    break
                if argname not in fixturedef.argnames:
                    break
    result = frozenset(rigs)
    item.stash[RIGSET_KEY] = result
    return result


class RigSelection(NamedTuple):
    """The rigs a run selects, and whether that was the default (neither `--hwi-rigs` nor `HWI_RIGS` set)."""

    rigs: frozenset[str]
    default: bool


def rig_names(text: str) -> set[str]:
    """Split a comma-separated rig list into its names."""
    return {name.strip() for name in text.split(",")} - {""}


def wants_rig_list(cli: str | None) -> bool:
    """Whether `--hwi-rigs` (`cli`) asks to list the suite's rigs: any `?` among its names."""
    return cli is not None and "?" in rig_names(cli)


def known_rigs(items: Iterable[pytest.Item]) -> frozenset[str]:
    """Return every rig the suite knows: the registered ones plus any the collected `items` use."""
    known = set(registered_rigs())
    for item in items:
        known |= item_rigs(item)
    return frozenset(known)


def parse_rig_selection(cli: str | None, env: str | None, known: Iterable[str]) -> RigSelection:
    """Return the rigs a run selects, from `--hwi-rigs` (`cli`) or else `HWI_RIGS` (`env`).

    With neither, every known rig is selected. `none` selects no rig. An unknown name in `--hwi-rigs`
    is a usage error. In `HWI_RIGS` it's ignored, since a machine's profile lists every rig it has,
    across all its projects.
    """
    known = frozenset(known)
    if cli is not None:
        text, strict = cli, True
    elif env and env.strip():
        text, strict = env, False
    else:
        return RigSelection(known, default=True)
    names = rig_names(text)
    names.discard("none")
    unknown = names - known
    if unknown and strict:
        raise pytest.UsageError(f"--hwi-rigs: unknown rig {', '.join(sorted(unknown))}. {_known_text(known)}")
    return RigSelection(frozenset(names & known), default=False)


#: Where a run's rig selection comes from.
FROM_CLI, FROM_ENV = "--hwi-rigs", "HWI_RIGS"


@dataclass
class RunSelection:
    """The rigs a run selects, where that came from, and what default selection learned from `available()`."""

    #: Rigs the run selects.
    rigs: frozenset[str]
    #: Every rig the suite knows.
    known: frozenset[str]
    #: `--hwi-rigs`, `HWI_RIGS`, or None for default selection (every rig this machine has).
    source: str | None
    #: Each rig's `available()`, for the rigs default selection asked.
    availability: dict[str, bool | None] = field(default_factory=dict)

    @property
    def default(self) -> bool:
        """Whether every rig was selected by default, because neither `--hwi-rigs` nor `HWI_RIGS` was set."""
        return self.source is None

    @property
    def not_here(self) -> list[str]:
        """Rigs default selection left out because `available()` said this machine lacks them."""
        return sorted(name for name, ok in self.availability.items() if ok is False)

    def why_not(self, name: str, probe_rs_problem: str | None = None) -> str | None:
        """Why the run doesn't select rig `name`, or None if it does."""
        if name in self.rigs:
            return None
        if self.source is not None:
            return f"not in {self.source}"
        if probe_rs_problem:
            return f"can't find the bench hardware ({probe_rs_problem})"
        return "not on this machine"


def select_rigs(cli: str | None, env: str | None, items: Iterable[pytest.Item]) -> RunSelection:
    """Work out the rigs a run with `--hwi-rigs` `cli` and `HWI_RIGS` `env` selects, for the collected `items`.

    Default selection asks each rig's `available()`, and leaves out the ones this machine doesn't have.
    """
    known = known_rigs(items)
    parsed = parse_rig_selection(cli, env, known)
    if not parsed.default:
        return RunSelection(parsed.rigs, known, FROM_CLI if cli is not None else FROM_ENV)
    registered = registered_rigs()
    availability = {name: registered[name].available() for name in sorted(parsed.rigs) if name in registered}
    rigs = parsed.rigs - {name for name, ok in availability.items() if ok is False}
    return RunSelection(rigs, known, None, availability)


def preview_cli(cli: str) -> str | None:
    """The `--hwi-rigs` a listing (`cli` with `?`) previews: its other names, or None (unset) if `?` is alone."""
    names = rig_names(cli) - {"?"}
    return ",".join(sorted(names)) if names else None


def split_by_selection(
    items: Iterable[pytest.Item], rigs: frozenset[str]
) -> tuple[list[pytest.Item], list[pytest.Item]]:
    """Split `items` into the tests a run selecting `rigs` keeps, and the ones it deselects."""
    keep: list[pytest.Item] = []
    drop: list[pytest.Item] = []
    for item in items:
        (keep if item_rigs(item) <= rigs else drop).append(item)
    return keep, drop


def _known_text(known: frozenset[str]) -> str:
    if not known:
        return "This suite defines no rigs."
    return "Rigs this suite knows: " + ", ".join(sorted(known))


def order_by_rig(items: Sequence[pytest.Item]) -> list[pytest.Item]:
    """Group `items` by rig set, ordering the groups so consecutive groups share as many rigs as possible.

    Each group keeps its collected order. The first group is the one collected first; each next group is
    the remaining one sharing the most rigs with the current one, ties going to the one collected first.
    """
    groups: dict[frozenset[str], list[pytest.Item]] = {}
    for item in items:
        groups.setdefault(item_rigs(item), []).append(item)
    remaining = list(groups)  # in order of first appearance
    ordered: list[pytest.Item] = []
    current = remaining.pop(0) if remaining else frozenset()
    if groups:
        ordered.extend(groups[current])
    while remaining:
        best = max(range(len(remaining)), key=lambda i: (len(remaining[i] & current), -i))
        current = remaining.pop(best)
        ordered.extend(groups[current])
    return ordered
