"""Tests for edeploy's API: every exported name imports, and the edeploy types its exported names take or return are
exported (probectl's and boardspec's types belong to their own APIs)."""

from __future__ import annotations

import dataclasses
import importlib
import inspect
import re
import sys
import types
from collections.abc import Iterator
from typing import Any

import boardspec
import edeploy
import probectl


def _annotations(obj: Any) -> Iterator[tuple[str, str, Any]]:
    """`(where, annotation, module)` for every annotation of an exported function or class's public members."""
    if inspect.isclass(obj):
        module = sys.modules[obj.__module__]
        if dataclasses.is_dataclass(obj):
            for f in dataclasses.fields(obj):
                yield f"{obj.__name__}.{f.name}", str(f.type), module
        for name, member in vars(obj).items():
            if name.startswith("_") and name != "__init__":
                continue
            if isinstance(member, (classmethod, staticmethod)):
                member = member.__func__
            if isinstance(member, property):
                member = member.fget
            if inspect.isfunction(member):
                for annotation in member.__annotations__.values():
                    yield f"{obj.__name__}.{name}", str(annotation), module
    elif inspect.isfunction(obj):
        wrapped = inspect.unwrap(obj)
        for annotation in wrapped.__annotations__.values():
            yield obj.__name__, str(annotation), sys.modules[wrapped.__module__]


def _named_types(annotation: str, module: Any) -> Iterator[str]:
    """The names in `annotation` that are edeploy's own types (classes or type aliases)."""
    for name in re.findall(r"[A-Za-z_]\w*", annotation):
        if name in probectl.__all__ or name in boardspec.__all__:
            continue
        value = vars(module).get(name)
        if inspect.isclass(value) and value.__module__.startswith("edeploy."):
            yield name
        elif isinstance(value, (types.UnionType, types.GenericAlias)) or getattr(value, "__module__", "") == "typing":
            yield name  # a type alias defined in the package, such as `Echo` or `Ask`


def test_every_exported_name_imports() -> None:
    for name in edeploy.__all__:
        assert getattr(importlib.import_module("edeploy"), name) is not None, name


def test_types_in_the_api_are_exported() -> None:
    missing = set()
    for name in edeploy.__all__:
        for where, annotation, module in _annotations(getattr(edeploy, name)):
            missing |= {f"{where}: {t}" for t in _named_types(annotation, module) if t not in edeploy.__all__}
    assert not missing
