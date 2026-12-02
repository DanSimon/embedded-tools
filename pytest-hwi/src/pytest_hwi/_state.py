"""Per-session state shared between the plugin hooks and the rig fixtures."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

#: Attribute set on a rig fixture's function, holding the rigs it provides.
RIGS_ATTR = "_pytest_hwi_rigs"


@dataclass
class SessionState:
    """What one pytest session knows about its rigs."""

    #: Rigs whose locks this session holds.
    locked: set[str] = field(default_factory=set)
    #: Rigs that stayed undetected for their whole settle time in this session.
    timed_out: set[str] = field(default_factory=set)
    #: Whether this session only lists the suite's rigs (`--hwi-rigs '?'`): no selection, locks or recording.
    listing_rigs: bool = False
    #: Whether this session checks its rigs (`--hwi-check`) instead of running tests.
    checking: bool = False
    #: Whether every rig was selected by default, because neither `--hwi-rigs` nor `HWI_RIGS` was set.
    default_selection: bool = False
    #: Each rig's `available()`, for the rigs selection asked.
    availability: dict[str, bool | None] = field(default_factory=dict)
    #: Selected rigs that aren't on this machine, so got no lease, with why.
    unavailable: dict[str, str] = field(default_factory=dict)
    #: Rigs whose `verify` ran this session: None if it passed, else its failure.
    verified: dict[str, str | None] = field(default_factory=dict)


#: Where the session's state lives on the pytest config.
STATE_KEY = pytest.StashKey[SessionState]()
