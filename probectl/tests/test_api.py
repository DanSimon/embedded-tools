"""Tests for probectl's API: every exported name imports, and the types its exported names take or return are exported."""

from __future__ import annotations

import dataclasses
import importlib
import inspect
import re
import sys
import types
from collections.abc import Iterator
from typing import Any

import probectl

#: Public members that aren't part of the API: undocumented, and free to change.
INTERNAL = {"Bench.open_dap"}


def _annotations(obj: Any) -> Iterator[tuple[str, str, Any]]:
    """`(where, annotation, module)` for every annotation of an exported function or class's public members."""
    if inspect.isclass(obj):
        module = sys.modules[obj.__module__]
        if dataclasses.is_dataclass(obj):
            for f in dataclasses.fields(obj):
                yield f"{obj.__name__}.{f.name}", str(f.type), module
        for name, member in vars(obj).items():
            where = f"{obj.__name__}.{name}"
            if (name.startswith("_") and name != "__init__") or where in INTERNAL:
                continue
            if isinstance(member, (classmethod, staticmethod)):
                member = member.__func__
            if isinstance(member, property):
                member = member.fget
            if inspect.isfunction(member):
                for annotation in member.__annotations__.values():
                    yield where, str(annotation), module
    elif inspect.isfunction(obj):
        for annotation in obj.__annotations__.values():
            yield obj.__name__, str(annotation), sys.modules[obj.__module__]


def _named_types(annotation: str, module: Any) -> Iterator[str]:
    """The names in `annotation` that are the package's own types (classes or type aliases)."""
    for name in re.findall(r"[A-Za-z_]\w*", annotation):
        value = vars(module).get(name)
        if inspect.isclass(value) and value.__module__.startswith("probectl."):
            yield name
        elif isinstance(value, (types.UnionType, types.GenericAlias)) or getattr(value, "__module__", "") == "typing":
            yield name  # a type alias defined in the package, such as `OnWait` or `Resource`


def test_every_exported_name_imports() -> None:
    for name in probectl.__all__:
        assert getattr(importlib.import_module("probectl"), name) is not None, name


def test_types_in_the_api_are_exported() -> None:
    missing = set()
    for name in probectl.__all__:
        for where, annotation, module in _annotations(getattr(probectl, name)):
            missing |= {f"{where}: {t}" for t in _named_types(annotation, module) if t not in probectl.__all__}
    assert not missing
