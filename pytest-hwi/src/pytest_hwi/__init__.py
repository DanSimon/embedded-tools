"""pytest-hwi: a pytest plugin for hardware integration tests (rig fixtures, leases, ordering, commit statuses).

The names exported here are the library's API; submodules are internal.
"""

from boardspec import LoadedSpecs, MissingFact, Needs, NeedsError, Spec, SpecError, load_specs
from pytest_hwi.bench import BenchRig, BenchWarning, WrongBoard, session_bench
from pytest_hwi.progress import Step, step
from pytest_hwi.rig import Rig, RigCheckFailed, RigNotDetected, RigUnavailable, rig_fixture

__all__ = [
    "BenchRig",
    "BenchWarning",
    "LoadedSpecs",
    "MissingFact",
    "Needs",
    "NeedsError",
    "Rig",
    "RigCheckFailed",
    "RigNotDetected",
    "RigUnavailable",
    "Spec",
    "SpecError",
    "Step",
    "WrongBoard",
    "load_specs",
    "rig_fixture",
    "session_bench",
    "step",
]
