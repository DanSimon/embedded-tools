"""probectl: an inventory of a machine's debug probes and boards, with per-user leases on probe ports.

The names exported here are the library's API; submodules are internal.
"""

from probectl.bench import (
    AnyBoardTarget,
    Bench,
    BoardTarget,
    Lease,
    MatchTarget,
    Option,
    Pick,
    ProbeTagTarget,
    ProbeTarget,
    Resource,
    Target,
)
from probectl.errors import BenchError, NotFound, NotPresent
from probectl.inventory import UNSET, Board, Inventory, Placement, Probe, parse_port
from probectl.locks import (
    Busy,
    Holder,
    Locks,
    OnWait,
    Overlap,
    Pool,
    describe_holder,
    holder_info,
    holder_name,
    repo_and_worktree,
)
from probectl.probe_rs import Attach, ListedProbe, ProbeRs, ProbeRsError, Selector
from probectl.scan import AddProbe, ExistingBoard, Found, Identify, Identity, NewBoard, PortResult, ScanReport, scan

__all__ = [
    "UNSET",
    "AddProbe",
    "AnyBoardTarget",
    "Attach",
    "Bench",
    "BenchError",
    "Board",
    "BoardTarget",
    "Busy",
    "ExistingBoard",
    "Found",
    "Holder",
    "Identify",
    "Identity",
    "Inventory",
    "Lease",
    "ListedProbe",
    "Locks",
    "MatchTarget",
    "NewBoard",
    "NotFound",
    "NotPresent",
    "OnWait",
    "Option",
    "Overlap",
    "Pick",
    "Placement",
    "Pool",
    "PortResult",
    "Probe",
    "ProbeRs",
    "ProbeRsError",
    "ProbeTagTarget",
    "ProbeTarget",
    "Resource",
    "ScanReport",
    "Selector",
    "Target",
    "describe_holder",
    "holder_info",
    "holder_name",
    "parse_port",
    "repo_and_worktree",
    "scan",
]
