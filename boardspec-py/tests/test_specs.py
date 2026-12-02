"""Tests for the board spec reader: the shared conformance fixtures in `boardspec/tests/conformance/`, which the Rust
crate's tests run too (flat specs, composed specs, needs), and the Python side's own API (missing facts, needs from
mappings, the unmet-need text, specs built directly and pickled)."""

from __future__ import annotations

import copy
import json
import pickle
import re
from pathlib import Path

import pytest

from boardspec import (
    MissingFact,
    Needs,
    NeedsError,
    Spec,
    SpecError,
    load_specs,
    spec_dir,
    unmet_text,
)

CONFORMANCE = Path(__file__).resolve().parents[2] / "boardspec" / "tests" / "conformance"
"""The fixtures both readers must agree on."""

SPECS = CONFORMANCE / "specs"

COMPOSED = CONFORMANCE / "composed"
"""A specs directory whose specs build on others, with building blocks in subfolders."""

COMPOSED_BAD = CONFORMANCE / "composed_bad"


def _json(name: str) -> object:
    """A fixture file's contents."""
    return json.loads((CONFORMANCE / name).read_text())


FLAT: dict[str, dict[str, str]] = _json("flat.json")  # type: ignore[assignment]
BAD: dict[str, str] = _json("bad.json")  # type: ignore[assignment]
NEEDS: list[dict[str, object]] = _json("needs.json")  # type: ignore[assignment]
CASES: list[dict[str, object]] = _json("cases.json")  # type: ignore[assignment]
COMPOSED_SPECS: dict[str, dict[str, object]] = _json("composed.json")  # type: ignore[assignment]
COMPOSED_ERRORS: dict[str, str] = _json("composed_bad.json")  # type: ignore[assignment]


def test_every_fixture_spec_is_listed() -> None:
    assert sorted(p.stem for p in SPECS.glob("*.yaml")) == sorted(FLAT)
    assert sorted(p.name for p in (CONFORMANCE / "bad").glob("*.yaml")) == sorted(BAD)


@pytest.mark.parametrize("name", sorted(COMPOSED_SPECS))
def test_composed(name: str) -> None:
    want = COMPOSED_SPECS[name]
    spec = Spec.load(COMPOSED, name)
    assert spec.name == name
    assert spec.path == COMPOSED / f"{name}.yaml"
    assert spec.facts == want["facts"]
    assert {path: spec.origin(path) for path in spec.facts} == want["origins"]
    assert spec.origins == want["origins"]
    assert spec.files == tuple(COMPOSED / str(f) for f in want["files"])  # type: ignore[attr-defined]
    assert spec.origin("no.such.fact") is None


def test_only_the_top_folder_holds_boards() -> None:
    loaded = load_specs(COMPOSED)
    assert loaded.errors == ()
    assert [s.name for s in loaded.specs] == sorted(n for n in COMPOSED_SPECS if "/" not in n)
    for spec in loaded.specs:
        assert spec == Spec.load(COMPOSED, spec.name), "two loads of one spec are equal"


def test_every_broken_composition_is_listed() -> None:
    assert sorted(p.name for p in COMPOSED_BAD.iterdir()) == sorted(COMPOSED_ERRORS)


@pytest.mark.parametrize("case", sorted(COMPOSED_ERRORS))
def test_composed_bad(case: str) -> None:
    directory = COMPOSED_BAD / case
    file = directory / "board.yaml"
    expected = f"{file}: {COMPOSED_ERRORS[case]}"
    with pytest.raises(SpecError) as error:
        Spec.load(directory, "board")
    assert str(error.value) == expected
    assert error.value.file == file
    with pytest.raises(SpecError) as error:
        Spec.load_file(file)
    assert str(error.value) == expected
    loaded = load_specs(directory)
    assert loaded.specs == ()
    assert [str(e) for e in loaded.errors] == [expected]


def test_blocks_load_by_reference() -> None:
    spec = Spec.load(COMPOSED, "modules/bc15m")
    assert spec.name == "modules/bc15m"
    assert spec.origin("module.model") == "modules/bc15m"
    assert spec.origin("chip.model") == "chips/nrf54l15"
    assert spec.origin("chip") is None
    assert spec.files[0] == spec.path
    for bad in ["/abs", "a/", "a//b", "../x", "a/./b", "."]:
        with pytest.raises(SpecError, match=f'invalid spec name "{re.escape(bad)}"$'):
            Spec.load(COMPOSED, bad)


def test_reserved_keys_are_only_reserved_at_the_top(tmp_path: Path) -> None:
    (tmp_path / "x.yaml").write_text("board:\n  extends: y\n  include: z\n")
    spec = Spec.load(tmp_path, "x")
    assert dict(spec.facts) == {"board.extends": "y", "board.include": "z"}


@pytest.mark.parametrize("name", sorted(FLAT))
def test_flat(name: str) -> None:
    spec = Spec.load(SPECS, name)
    assert spec.name == name
    assert spec.path == SPECS / f"{name}.yaml"
    assert spec.facts == FLAT[name]
    assert list(spec.facts) == sorted(FLAT[name])


@pytest.mark.parametrize("file", sorted(BAD))
def test_bad(file: str) -> None:
    path = CONFORMANCE / "bad" / file
    with pytest.raises(SpecError) as error:
        Spec.load_file(path)
    assert str(error.value).startswith(f"{path}: ")
    assert error.value.message.startswith(BAD[file])
    assert error.value.brief().startswith(f"{file}: ")


def test_case_names_are_unique() -> None:
    names = [c["name"] for c in CASES]
    assert len(names) == len(set(names))


@pytest.mark.parametrize("case", CASES, ids=[str(c["name"]) for c in CASES])
def test_case(tmp_path: Path, case: dict[str, object]) -> None:
    file = tmp_path / f"{case['name']}.yaml"
    file.write_bytes(str(case["text"]).encode("utf-8", "surrogatepass"))
    if "facts" in case:
        assert dict(Spec.load_file(file).facts) == case["facts"]
        return
    with pytest.raises(SpecError) as error:
        Spec.load_file(file)
    assert str(error.value).startswith(f"{file}: ")
    assert error.value.message.startswith(str(case["error"]))


@pytest.mark.parametrize("case", NEEDS, ids=[str(c["needs"]) for c in NEEDS])
def test_needs(case: dict[str, object]) -> None:
    text = case["needs"]
    assert isinstance(text, str)
    if "error" in case:
        with pytest.raises(NeedsError) as error:
            Needs.parse(text)
        assert str(case["error"]) in str(error.value)
        return
    needs = Needs.parse(text)
    specs = load_specs(SPECS).specs
    assert sorted(s.name for s in specs if needs.satisfied_by(s)) == case["matches"]
    assert Needs.parse(str(needs)) == needs


def test_load_specs_keeps_going_past_bad_files(tmp_path: Path) -> None:
    (tmp_path / "b.yaml").write_text("chip:\n  model: x\n")
    (tmp_path / "a.yaml").write_text("chip:\n  model: [x]\n")
    (tmp_path / "notes.md").write_text("not a spec")
    (tmp_path / "sub.yaml").mkdir()
    loaded = load_specs(tmp_path)
    assert [s.name for s in loaded.specs] == ["b"]
    assert [e.brief() for e in loaded.errors] == ["a.yaml: chip.model: lists aren't allowed"]
    with pytest.raises(SpecError, match="can't read the directory"):
        load_specs(tmp_path / "nope")


def test_load_errors(tmp_path: Path) -> None:
    with pytest.raises(SpecError, match=r"widget9\.yaml: no such spec$"):
        Spec.load(SPECS, "widget9")
    with pytest.raises(SpecError, match=r'invalid spec name "\.\./specs/widget5_1"$'):
        Spec.load(SPECS, "../specs/widget5_1")
    (tmp_path / "latin.yaml").write_bytes(b"a: caf\xe9\n")
    with pytest.raises(SpecError, match="isn't UTF-8 text"):
        Spec.load(tmp_path, "latin")
    (tmp_path / "broken.yaml").write_text("a:\n  b: c\n d: e\n")
    with pytest.raises(SpecError, match=r"broken\.yaml: invalid YAML at line 3, column 2: "):
        Spec.load(tmp_path, "broken")


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("a:\n  b: ''", "a.b: empty or null value"),
        ("? [x]\n: y", "a key must be text"),
        ("a:\n  !!str b: c", "a: tags aren't allowed"),
        ("!!map\na: b", "tags aren't allowed"),
        ("&top\na: b", "anchors and aliases aren't allowed"),
        ("a: b\n---\nc: d", "several documents aren't allowed"),
        ("a:\n  b: c\n  b: d", "a.b: duplicate key"),
    ],
)
def test_more_errors(tmp_path: Path, text: str, error: str) -> None:
    (tmp_path / "x.yaml").write_text(text)
    with pytest.raises(SpecError) as raised:
        Spec.load(tmp_path, "x")
    assert raised.value.message == error


def _nested(levels: int) -> str:
    """A spec whose mappings nest `levels` deep, the top level included, with one fact in the deepest."""
    return "".join(f"{'  ' * i}k{i + 1}:\n" for i in range(levels - 1)) + f"{'  ' * (levels - 1)}x: y\n"


def test_nesting_depth(tmp_path: Path) -> None:
    file = tmp_path / "deep.yaml"
    file.write_text(_nested(64))
    assert list(Spec.load_file(file).facts) == [".".join(f"k{i}" for i in range(1, 64)) + ".x"]
    held_by = ".".join(f"k{i}" for i in range(1, 65))
    for levels in (65, 5000):
        file.write_text(_nested(levels))
        with pytest.raises(SpecError) as error:
            Spec.load_file(file)
        assert error.value.message == f"{held_by}: mappings nested more than 64 deep aren't allowed"


def test_parser_failures_are_load_errors(tmp_path: Path) -> None:
    (tmp_path / "a.yaml").write_text("a: b\n")
    (tmp_path / "deep.yaml").write_text(_nested(5000))
    (tmp_path / "escape.yaml").write_text('a: "\\U00110000"\n')
    loaded = load_specs(tmp_path)
    assert [s.name for s in loaded.specs] == ["a"]
    assert [e.file.name for e in loaded.errors] == ["deep.yaml", "escape.yaml"]
    assert loaded.errors[0].message.endswith("mappings nested more than 64 deep aren't allowed")
    assert loaded.errors[1].message.startswith("invalid YAML")


def test_missing_facts_name_what_is_nearby() -> None:
    spec = Spec.load(SPECS, "widget5_1")
    assert spec["bmp.addr"] == "0x46"
    assert spec.get("bmp.addr") == "0x46"
    assert spec.get("bmp.nope") is None
    assert spec.get("bmp.nope", "x") == "x"
    assert "bmp.addr" in spec
    assert "bmp" not in spec
    with pytest.raises(KeyError) as error:
        spec["chip.family"]
    assert isinstance(error.value, MissingFact)
    assert str(error.value) == "widget5_1 has no fact chip.family (nearby: chip.mfg, chip.model, chip.series)"
    assert str(spec.missing("rust")) == "widget5_1 has no fact rust (nearby: rust.features, rust.target)"
    assert str(spec.missing("epd.cs_pin")) == "widget5_1 has no fact epd.cs_pin"


def test_needs_from_a_mapping() -> None:
    needs = Needs.parse({"bmp.model": "bmp581", "chip.series": "nrf52"})
    assert needs == Needs.parse("bmp.model=bmp581 chip.series=nrf52")
    assert Needs.parse(needs) is needs
    with pytest.raises(NeedsError, match="names no facts"):
        Needs.parse({})
    with pytest.raises(NeedsError, match='invalid path "a b"'):
        Needs.parse({"a b": "x"})
    with pytest.raises(NeedsError, match=r"bmp\.addr's value must be text, not 70"):
        Needs.parse({"bmp.addr": 70})  # type: ignore[dict-item]


def test_needs_built_directly_are_checked() -> None:
    assert Needs((("a.b", "x"),)) == Needs.parse("a.b=x")
    with pytest.raises(NeedsError, match='invalid path "bad path"'):
        Needs((("bad path", ""),))
    with pytest.raises(NeedsError, match=r"a\.b has an empty value"):
        Needs((("a.b", ""),))
    with pytest.raises(NeedsError, match="names no facts"):
        Needs(())
    with pytest.raises(NeedsError, match="pairs, not 'a=b'"):
        Needs("a=b")  # type: ignore[arg-type]
    with pytest.raises(NeedsError, match=r"pairs, not \('a', 'b', 'c'\)"):
        Needs((("a", "b", "c"),))  # type: ignore[arg-type]


def test_needs_report_the_first_bad_item() -> None:
    with pytest.raises(NeedsError, match='invalid path "a b"'):
        Needs.parse("'a b=1' noeq")
    with pytest.raises(NeedsError, match='"noeq" isn\'t PATH=VALUE'):
        Needs.parse("noeq 'a b=1'")


def test_specs_hash_and_their_facts_are_read_only() -> None:
    spec = Spec.load(SPECS, sorted(FLAT)[0])
    same = Spec.load(SPECS, spec.name)
    assert hash(spec) == hash(same) and spec == same
    assert {spec, same} == {spec}
    assert spec != Spec(spec.name, spec.path, {"other": "fact"})
    path = next(iter(spec.facts))
    with pytest.raises(TypeError):
        spec.facts[path] = "changed"  # type: ignore[index]
    facts = {"a": "1"}
    built = Spec("x", Path("x.yaml"), facts)
    facts["a"] = "2"
    assert built["a"] == "1"


def test_specs_pickle_and_copy() -> None:
    for spec in (Spec.load(SPECS, sorted(FLAT)[0]), Spec.load(COMPOSED, "motion1")):
        for copied in (pickle.loads(pickle.dumps(spec)), copy.deepcopy(spec), copy.copy(spec)):
            assert copied == spec and hash(copied) == hash(spec)
            assert copied.files == spec.files and copied.origins == spec.origins
            with pytest.raises(TypeError):
                copied.facts["x"] = "y"  # type: ignore[index]
            with pytest.raises(TypeError):
                copied.origins["x"] = "y"  # type: ignore[index]


def test_specs_built_directly_are_their_own_origin_and_file() -> None:
    plain = Spec.load(SPECS, "widget5_1")
    assert plain.files == (plain.path,)
    assert set(plain.origins.values()) == {"widget5_1"}
    built = Spec(plain.name, plain.path, plain.facts)
    assert built == plain
    assert built.files == (plain.path,) and built.origins == plain.origins
    with pytest.raises(ValueError, match="origins must name every fact"):
        Spec("x", Path("x.yaml"), {"a": "1"}, {"b": "x"})
    composed = Spec.load(COMPOSED, "baro1")
    assert composed != Spec(composed.name, composed.path, composed.facts)


def test_needs_display_parses_back() -> None:
    needs = Needs.from_pairs([("a", "x y"), ("b", "it's"), ("c", "0x46")])
    assert str(needs) == "a='x y' b='it'\"'\"'s' c=0x46"
    assert Needs.parse(str(needs)) == needs


def test_fitting_orders_fewest_facts_first() -> None:
    specs = load_specs(SPECS).specs
    assert [s.name for s in Needs.parse("chip.model=nrf54l15").fitting(specs)] == ["dk54l15", "widget6"]
    assert Needs.parse("chip.model=nrf99").fitting(specs) == []


def test_unmet_text() -> None:
    specs = load_specs(SPECS).specs

    def unmet(text: str) -> str:
        return unmet_text(Needs.parse(text), specs, "DIR")

    assert (
        unmet("bmp.model=bmp280")
        == "no spec has bmp.model=bmp280 (bmp.model is bmp390 or bmp581 in the 5 specs in DIR)"
    )
    assert unmet("bmp.modle=bmp581") == "no spec has bmp.modle=bmp581 (the 5 specs in DIR have no bmp.modle)"
    assert unmet("bmp.model=bmp390 chip.series=nrf54") == (
        "no spec has all of bmp.model=bmp390 chip.series=nrf54 "
        "(bmp.model=bmp390: nice_nano_bmp390; chip.series=nrf54: dk54l15, widget6)"
    )
    assert unmet("chip.series=nrf99 hex=1") == (
        "no spec has chip.series=nrf99 (chip.series is nrf52 or nrf54 in the 5 specs in DIR); "
        "no spec has hex=1 (hex is 0x46 in the 5 specs in DIR)"
    )
    assert unmet_text(Needs.parse("a=b"), specs[:1], "DIR") == "no spec has a=b (the 1 spec in DIR has no a)"
    assert unmet_text(Needs.parse("a=b"), (), "DIR") == "no specs in DIR"


def test_spec_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARDSPEC_DIR", "/path/to/specs")
    assert spec_dir() == Path("/path/to/specs")
    monkeypatch.setenv("BOARDSPEC_DIR", "")
    with pytest.raises(LookupError, match="BOARDSPEC_DIR isn't set"):
        spec_dir()
    monkeypatch.delenv("BOARDSPEC_DIR")
    with pytest.raises(LookupError, match="BOARDSPEC_DIR isn't set"):
        spec_dir()
    for value in ["specs", "./specs", "~/specs"]:
        monkeypatch.setenv("BOARDSPEC_DIR", value)
        with pytest.raises(LookupError) as raised:
            spec_dir()
        assert str(raised.value) == f'BOARDSPEC_DIR must be an absolute path, not "{value}"'
