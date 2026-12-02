"""Tests for ordering tests by rig set."""

from __future__ import annotations

import pytest

from .conftest import Bench


def collected(result: pytest.RunResult) -> list[str]:
    return [line.split("::", 1)[1] for line in result.outlines if "::" in line]


def test_doc_example(bench: Bench) -> None:
    bench.conftest("board = rig_fixture(FileRig('x'), FileRig('y'))\n")
    bench.pytester.makepyfile("def test_a(board):\n    pass\n\ndef test_b(board):\n    pass\n")
    result = bench.pytester.runpytest("--collect-only", "-q")
    assert collected(result) == ["test_a[x]", "test_b[x]", "test_a[y]", "test_b[y]"]
    result = bench.pytester.runpytest("--collect-only", "-q", "--hwi-keep-order")
    assert collected(result) == ["test_a[x]", "test_a[y]", "test_b[x]", "test_b[y]"]


def test_overlapping_rig_sets(bench: Bench) -> None:
    bench.conftest("x = rig_fixture(FileRig('x'))\ny = rig_fixture(FileRig('y'))\nz = rig_fixture(FileRig('z'))\n")
    bench.pytester.makepyfile(
        """
        def test_1(x): pass
        def test_2(y): pass
        def test_3(): pass
        def test_4(x, y): pass
        def test_5(y, z): pass
        def test_6(x): pass
        """
    )
    result = bench.pytester.runpytest("--collect-only", "-q")
    # {x} first; then {x,y} (shares x); then {y} and {y,z} tie on one shared rig, {y} collected first; then {y,z}; then {}
    assert collected(result) == ["test_1", "test_6", "test_4", "test_2", "test_5", "test_3"]


def test_keyword_selection_applies(bench: Bench) -> None:
    bench.conftest("board = rig_fixture(FileRig('x'), FileRig('y'))\n")
    bench.pytester.makepyfile("def test_a(board):\n    pass\n\ndef test_b(board):\n    pass\n")
    result = bench.pytester.runpytest("--collect-only", "-q", "-k", "test_b")
    assert collected(result) == ["test_b[x]", "test_b[y]"]


def test_rigless_suite_keeps_order(bench: Bench) -> None:
    bench.pytester.makepyfile("def test_b(): pass\ndef test_a(): pass\n")
    result = bench.pytester.runpytest("--collect-only", "-q")
    assert collected(result) == ["test_b", "test_a"]
