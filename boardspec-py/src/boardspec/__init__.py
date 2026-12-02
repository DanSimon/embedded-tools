"""boardspec: the Python reader of board specs, the YAML files of facts about each kind of board.

The names exported here are the library's API; submodules are internal.
"""

from boardspec.spec import (
    BOARD_VAR,
    DIR_VAR,
    LABEL,
    LoadedSpecs,
    MissingFact,
    Needs,
    NeedsError,
    Spec,
    SpecError,
    load_specs,
    spec_dir,
    unmet_text,
)

__all__ = [
    "BOARD_VAR",
    "DIR_VAR",
    "LABEL",
    "LoadedSpecs",
    "MissingFact",
    "Needs",
    "NeedsError",
    "Spec",
    "SpecError",
    "load_specs",
    "spec_dir",
    "unmet_text",
]
