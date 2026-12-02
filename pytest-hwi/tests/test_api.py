"""Tests for pytest-hwi's API: every exported name imports, and the types its exported names take or return are
exported (or are probectl's, boardspec's or pytest's), and the spec names are boardspec's own."""

from __future__ import annotations

import dataclasses
import inspect
import re
import sys
import types
from collections.abc import Iterator
from typing import Any

import boardspec
import probectl
import pytest_hwi


def _annotations(obj: Any) -> Iterator[tuple[str, str, Any]]:
    """`(where, annotation, module)` for every annotation of an exported function or class's public members."""
    if inspect.isclass(obj):
        module = sys.modules[obj.__module__]
        if dataclasses.is_dataclass(obj):
            for f in dataclasses.fields(obj):
                yield f"{obj.__name__}.{f.name}", str(f.type), module
        for klass in obj.__mro__:
            if not klass.__module__.startswith("pytest_hwi"):
                continue
            for name, member in vars(klass).items():
                if name.startswith("_") and name != "__init__":
                    continue
                if isinstance(member, (classmethod, staticmethod)):
                    member = member.__func__
                if isinstance(member, property):
                    member = member.fget
                if inspect.isfunction(member):
                    for annotation in member.__annotations__.values():
                        yield f"{obj.__name__}.{name}", str(annotation), sys.modules[klass.__module__]
    elif inspect.isfunction(obj):
        for annotation in obj.__annotations__.values():
            yield obj.__name__, str(annotation), sys.modules[obj.__module__]


def _own_types(annotation: str, module: Any) -> Iterator[str]:
    """The names in `annotation` that are pytest-hwi's own types (classes or type aliases)."""
    for name in re.findall(r"[A-Za-z_]\w*", annotation):
        value = vars(module).get(name)
        own_class = inspect.isclass(value) and value.__module__.startswith("pytest_hwi.")
        alias = isinstance(value, (types.UnionType, types.GenericAlias)) and name[0].isupper()
        if own_class or alias:
            yield name


def test_every_exported_name_imports() -> None:
    for name in pytest_hwi.__all__:
        assert getattr(pytest_hwi, name) is not None, name


def test_types_in_the_api_are_exported() -> None:
    exported = set(pytest_hwi.__all__) | set(probectl.__all__)
    missing = set()
    for name in pytest_hwi.__all__:
        for where, annotation, module in _annotations(getattr(pytest_hwi, name)):
            missing |= {f"{where}: {t}" for t in _own_types(annotation, module) if t not in exported}
    assert not missing


def test_spec_names_are_boardspecs() -> None:
    for name in ["LoadedSpecs", "MissingFact", "Needs", "NeedsError", "Spec", "SpecError", "load_specs"]:
        assert getattr(pytest_hwi, name) is getattr(boardspec, name), name
