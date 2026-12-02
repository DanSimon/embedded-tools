"""edeploy: build a Rust firmware for a board spec with cargo, and flash it to a bench board from probectl's
inventory with probe-rs.

The names exported here are the library's API; submodules are internal.
"""

from edeploy.boards import Ask, Candidate, Leased, borrowed, candidates, check_board, choose, label, leased, named
from edeploy.cargo import build
from edeploy.errors import Busy, EdeployError
from edeploy.plan import BuildPlan
from edeploy.probe_rs import attach, flash, run
from edeploy.project import Build, Project
from edeploy.runner import Echo

__all__ = [
    "Ask",
    "Build",
    "BuildPlan",
    "Busy",
    "Candidate",
    "Echo",
    "EdeployError",
    "Leased",
    "Project",
    "attach",
    "borrowed",
    "build",
    "candidates",
    "check_board",
    "choose",
    "flash",
    "label",
    "leased",
    "named",
    "run",
]
