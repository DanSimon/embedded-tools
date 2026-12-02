"""The board spec reader: one YAML file of facts per kind of board, each fact a dotted path to the text written in the
file, which can build on other specs (`extends`, `include`), and needs, the facts a consumer asks a board's spec to
have. The rules match the `boardspec` Rust crate's (its `tests/conformance/` fixtures pin both readers)."""

from __future__ import annotations

import os
import re
import shlex
from bisect import bisect_left
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple

import yaml

DIR_VAR = "BOARDSPEC_DIR"
"""The variable naming the directory of specs."""

BOARD_VAR = "BOARDSPEC_BOARD"
"""The variable naming the board a firmware build is for, by its spec's name."""

LABEL = "boardspec"
"""The inventory label key whose value names a board's spec: `boardspec=widget6`."""

EXTENSION = ".yaml"
"""The extension of a spec's file."""

EXTENDS = "extends"
"""The top-level key naming the spec a file builds on."""

INCLUDE = "include"
"""The top-level key naming the specs a file merges in, separated by spaces."""

_NULL_TEXTS = frozenset({"", "~", "null", "Null", "NULL"})
"""The texts of a value that count as empty or null."""

_KEY = re.compile(r"[A-Za-z0-9_-]+")
"""A valid key: letters, digits, `_` and `-`."""

_SPEC_NAME = re.compile(r"[A-Za-z0-9_.+-]+")
"""A valid spec name: letters, digits and `_.+-`."""

_PLAIN_VALUE = re.compile(r"[A-Za-z0-9_.,:/+=@%^-]+")
"""A need's value that needs no quoting to split back to itself."""


def is_key(key: str) -> bool:
    """Whether `key` is a valid key: letters, digits, `_` and `-`."""
    return _KEY.fullmatch(key) is not None


def is_path(path: str) -> bool:
    """Whether `path` is a valid path: keys joined by dots."""
    return all(is_key(key) for key in path.split("."))


def is_spec_name(name: str) -> bool:
    """Whether `name` is a valid spec name: letters, digits and `_.+-`."""
    return _SPEC_NAME.fullmatch(name) is not None


def is_reference(reference: str) -> bool:
    """Whether `reference` is a valid reference to a spec: spec names joined by `/`, none of them `.` or `..`."""
    return all(is_spec_name(part) and part not in (".", "..") for part in reference.split("/"))


class SpecError(Exception):
    """A spec's file can't be read or breaks the format; reads `FILE: [PATH: ]problem`."""

    def __init__(self, file: Path, message: str) -> None:
        super().__init__(f"{file}: {message}")
        self.file = file
        self.message = message

    def brief(self) -> str:
        """The error with just the file's name: `widget9.yaml: bmp.pins: lists aren't allowed`."""
        return f"{self.file.name}: {self.message}"


class MissingFact(KeyError):
    """A spec has no fact at `path`; `nearby` are the facts it has near there."""

    def __init__(self, spec: str, path: str, nearby: Sequence[str]) -> None:
        super().__init__(path)
        self.spec = spec
        self.path = path
        self.nearby = tuple(nearby)

    def __str__(self) -> str:
        text = f"{self.spec} has no fact {self.path}"
        return f"{text} (nearby: {', '.join(self.nearby)})" if self.nearby else text


class NeedsError(ValueError):
    """What is wrong with a need's text or mapping."""


def spec_dir() -> Path:
    """The directory named by `BOARDSPEC_DIR`; a `LookupError` says how to set it when it is unset, empty or relative."""
    value = os.environ.get(DIR_VAR)
    if not value:
        raise LookupError(f"{DIR_VAR} isn't set: point it at the directory of board specs")
    directory = Path(value)
    if not directory.is_absolute():
        raise LookupError(f'{DIR_VAR} must be an absolute path, not "{value}"')
    return directory


@dataclass(frozen=True)
class Spec:
    """One board spec: its name (the file's name without `.yaml`, or a building block's reference), its own file, its
    facts, by path, sorted, the reference of the file each fact's value came from (`origins`), and every file it was
    read from (`files`: its own first, then its parent's, then each include's, each once).

    Built directly, `origins` defaults to the spec's name for every fact and `files` to its own file. The facts and
    origins are read-only. Specs are equal when their names, files, facts and origins are, and hash by name and file.
    """

    name: str
    path: Path
    facts: Mapping[str, str] = field(repr=False, hash=False)
    origins: Mapping[str, str] = field(default_factory=dict, repr=False, hash=False)
    files: tuple[Path, ...] = field(default=(), repr=False, hash=False)

    def __post_init__(self) -> None:
        facts = dict(self.facts)
        origins = dict(self.origins) or dict.fromkeys(facts, self.name)
        if origins.keys() != facts.keys():
            raise ValueError(f"{self.name}: origins must name every fact, and only those")
        object.__setattr__(self, "facts", MappingProxyType(facts))
        object.__setattr__(self, "origins", MappingProxyType(origins))
        object.__setattr__(self, "files", tuple(self.files) or (self.path,))

    def __reduce__(
        self,
    ) -> tuple[type[Spec], tuple[str, Path, dict[str, str], dict[str, str], tuple[Path, ...]]]:
        # A mapping proxy can't be pickled or deep-copied: rebuild the spec from plain copies of its mappings.
        return type(self), (self.name, self.path, dict(self.facts), dict(self.origins), self.files)

    @classmethod
    def load(cls, directory: str | os.PathLike[str], name: str) -> Spec:
        """Loads the spec `name` from `directory/name.yaml`, composed with the specs it names. `name` can be a building
        block's reference (`modules/bc15m`), which is then its name."""
        directory = Path(directory)
        file = directory / f"{name}{EXTENSION}"
        if not is_reference(name):
            raise SpecError(file, f'invalid spec name "{name}"')
        if not file.exists():
            raise SpecError(file, "no such spec")
        return cls._composed(directory, name, file)

    @classmethod
    def load_file(cls, file: str | os.PathLike[str]) -> Spec:
        """Loads the spec in `file`, named after the file, resolving the specs it names from the file's folder. A
        building block in a subfolder resolves its references from its own folder this way: load it with `load`."""
        file = Path(file)
        name = file.stem
        if not is_spec_name(name):
            raise SpecError(file, f'invalid spec name "{name}"')
        return cls._composed(file.parent, name, file)

    @classmethod
    def _composed(cls, directory: Path, name: str, file: Path) -> Spec:
        """The spec `name`, read from `file` and composed with what it names from `directory`."""
        try:
            composed = _compose(directory, name, file, [name])
        except _Problem as e:
            raise SpecError(file, str(e)) from None
        return cls(name, file, dict(sorted(composed.facts.items())), composed.origins, tuple(composed.files))

    def origin(self, path: str) -> str | None:
        """The reference of the file whose value the spec has at `path`: its own name for its own facts, else the
        first include that gives it, else the parent's origin. `None` for a path the spec doesn't have."""
        return self.origins.get(path)

    def __getitem__(self, path: str) -> str:
        """The text of the fact at `path`; a `MissingFact` (a `KeyError`) names what the spec has near there."""
        try:
            return self.facts[path]
        except KeyError:
            raise self.missing(path) from None

    def get(self, path: str, default: str | None = None) -> str | None:
        """The text of the fact at `path`, or `default`."""
        return self.facts.get(path, default)

    def __contains__(self, path: object) -> bool:
        return path in self.facts

    def missing(self, path: str) -> MissingFact:
        """The error for a missing `path`: nearby are the facts under it, or else those beside it."""

        def under(prefix: str) -> list[str]:
            return [p for p in self.facts if p.startswith(f"{prefix}.")]

        nearby = under(path)
        if not nearby and "." in path:
            nearby = under(path.rpartition(".")[0])
        return MissingFact(self.name, path, nearby)


class LoadedSpecs(NamedTuple):
    """The specs a directory holds, sorted by name, and the errors of the files that failed to load, by file."""

    specs: tuple[Spec, ...]
    errors: tuple[SpecError, ...]


def load_specs(directory: str | os.PathLike[str]) -> LoadedSpecs:
    """Loads every board: each `*.yaml` file directly in `directory` (those in subfolders are building blocks, never
    boards), composed. A file that fails to load, or to compose, is an error in the result.

    Raises `SpecError` only if the directory itself can't be read."""
    directory = Path(directory)
    try:
        files = sorted(p for p in directory.iterdir() if p.suffix == EXTENSION and p.is_file())
    except OSError as e:
        raise SpecError(directory, f"can't read the directory: {e.strerror or e}") from e
    specs: list[Spec] = []
    errors: list[SpecError] = []
    for file in files:
        try:
            specs.append(Spec.load_file(file))
        except SpecError as e:
            errors.append(e)
    return LoadedSpecs(tuple(sorted(specs, key=lambda s: s.name)), tuple(errors))


@dataclass(frozen=True)
class Needs:
    """Facts a spec must all have, each an exact path and text, in the order given.

    Built directly, `Needs(facts)` checks its facts as `from_pairs` does.
    """

    facts: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        if isinstance(self.facts, (str, bytes)) or not isinstance(self.facts, Iterable):
            raise NeedsError(f"a need's facts are (path, value) pairs, not {self.facts!r}")
        object.__setattr__(self, "facts", _checked_facts(self.facts))

    @classmethod
    def parse(cls, needs: str | Mapping[str, str] | Needs) -> Needs:
        """A need from `PATH=VALUE` items split like a shell command line (`'...'`, `"..."` and `\\` quote; `#` is
        plain), or from a mapping of path to text."""
        if isinstance(needs, Needs):
            return needs
        if isinstance(needs, str):
            try:
                items = shlex.split(needs)
            except ValueError:
                raise NeedsError(f'unbalanced quotes in "{needs}"') from None
            return cls.from_items(items)
        return cls.from_pairs(needs.items())

    @classmethod
    def from_items(cls, items: Iterable[str]) -> Needs:
        """A need from `PATH=VALUE` items, one per string. The first bad item, in order, is the error."""

        def pairs() -> Iterator[tuple[str, str]]:
            for item in items:
                path, eq, value = item.partition("=")
                if not eq:
                    raise NeedsError(f'"{item}" isn\'t PATH=VALUE')
                yield path, value

        return cls.from_pairs(pairs())

    @classmethod
    def from_pairs(cls, pairs: Iterable[tuple[str, str]]) -> Needs:
        """A need from paths and values. The first bad pair, in order, is the error."""
        return cls(_checked_facts(pairs))

    def satisfied_by(self, spec: Spec) -> bool:
        """Whether `spec` has every fact, with exactly that text."""
        return all(spec.get(path) == value for path, value in self.facts)

    def fitting(self, specs: Iterable[Spec]) -> list[Spec]:
        """The specs that satisfy the need, fewest facts first, then by name."""
        return sorted((s for s in specs if self.satisfied_by(s)), key=lambda s: (len(s.facts), s.name))

    def __str__(self) -> str:
        """The need as one line that parses back to it."""
        return " ".join(f"{path}={_quote(value)}" for path, value in self.facts)


def _checked_facts(pairs: Iterable[object]) -> tuple[tuple[str, str], ...]:
    """`pairs` as a need's facts, checked one at a time, in order: a `NeedsError` names the first bad one."""
    facts: list[tuple[str, str]] = []
    for pair in pairs:
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise NeedsError(f"a need's facts are (path, value) pairs, not {pair!r}")
        path, value = pair
        if not isinstance(path, str) or not is_path(path):
            raise NeedsError(f'invalid path "{path}"')
        if not isinstance(value, str):
            raise NeedsError(f"{path}'s value must be text, not {value!r}")
        if not value:
            raise NeedsError(f"{path} has an empty value")
        if any(p == path for p, _ in facts):
            raise NeedsError(f"{path} is given twice")
        facts.append((path, value))
    if not facts:
        raise NeedsError("a need names no facts")
    return tuple(facts)


def unmet_text(needs: Needs, specs: Sequence[Spec], directory: str | os.PathLike[str]) -> str:
    """Why no spec in `specs` (those loaded from `directory`) satisfies `needs`, naming the facts no spec has and what
    the specs have instead: `no spec has bmp.model=bmp280 (bmp.model is bmp390 or bmp581 in the 5 specs in DIR)`."""
    if not specs:
        return f"no specs in {directory}"
    count = f"{len(specs)} spec{'' if len(specs) == 1 else 's'} in {directory}"
    unmet = [(path, value) for path, value in needs.facts if not any(s.get(path) == value for s in specs)]
    if unmet:
        reasons = []
        for path, value in unmet:
            seen = sorted({v for s in specs if (v := s.get(path)) is not None})
            if seen:
                reasons.append(f"no spec has {path}={_quote(value)} ({path} is {_either(seen)} in the {count})")
            else:
                have = "has" if len(specs) == 1 else "have"
                reasons.append(f"no spec has {path}={_quote(value)} (the {count} {have} no {path})")
        return "; ".join(reasons)
    each = "; ".join(
        f"{path}={_quote(value)}: {', '.join(s.name for s in specs if s.get(path) == value)}"
        for path, value in needs.facts
    )
    return f"no spec has all of {needs} ({each})"


def _either(values: Sequence[str]) -> str:
    """`a`, `a or b`, `a, b or c`."""
    return values[0] if len(values) == 1 else f"{', '.join(values[:-1])} or {values[-1]}"


def _quote(value: str) -> str:
    """`value`, single-quoted if it has anything a split would change (the same quoting as the Rust crate's)."""
    if _PLAIN_VALUE.fullmatch(value):
        return value
    return "'" + value.replace("'", "'\"'\"'") + "'"


class _Problem(Exception):
    """What is wrong with a spec's text: `PATH: problem`, or just the problem at the top level."""


class _Composed(NamedTuple):
    """A spec's composed facts, the reference of the file each fact's value came from, and every file read."""

    facts: dict[str, str]
    origins: dict[str, str]
    files: list[Path]


def _read(file: Path) -> dict[str, str]:
    """One file's own facts, the reserved keys included."""
    try:
        data = file.read_bytes()
    except OSError as e:
        raise _Problem(f"can't read it: {e.strerror or e}") from None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _Problem("isn't UTF-8 text") from None
    return _flatten(text)


def _compose(directory: Path, reference: str, file: Path, stack: list[str]) -> _Composed:
    """Composes the spec `reference`, whose file is `file`, resolving what it names from `directory`: the parent's
    facts, then the includes' (which must agree unless the file sets the path), then the file's own. `stack` is the
    references being composed, outermost first, to find cycles. The problem is the one in `file`, wrapped with each
    reference that reached a problem in another file (`extends modules/bc15m: ...`)."""
    own = _read(file)
    extends = _take(own, EXTENDS)
    include = _take(own, INCLUDE)
    if extends is not None and not is_reference(extends):
        raise _Problem(f'{EXTENDS}: invalid reference "{extends}"')
    includes: list[str] = []
    if include is not None:
        # Split on spaces alone, as the Rust crate does.
        for name in (name for name in include.split(" ") if name):
            if not is_reference(name):
                raise _Problem(f'{INCLUDE}: invalid reference "{name}"')
            if name == extends or name in includes:
                raise _Problem(f"{INCLUDE}: {name} is named twice")
            includes.append(name)
        if not includes:
            raise _Problem(f"{INCLUDE}: names no spec")

    facts: dict[str, str] = {}
    origins: dict[str, str] = {}
    files = [file]
    if extends is not None:
        parent = _reach(directory, EXTENDS, extends, stack)
        facts.update(parent.facts)
        origins.update(parent.origins)
        files.extend(parent.files)
    included: dict[str, tuple[str, str, str]] = {}  # path -> (text, origin, the include that gave it first)
    for name in includes:
        part = _reach(directory, INCLUDE, name, stack)
        for path in sorted(part.facts):
            value = part.facts[path]
            first = included.get(path)
            if first is None:
                included[path] = (value, part.origins[path], name)
            elif first[0] != value and path not in own:
                raise _Problem(f"{INCLUDE}: {path} is {first[0]} in {first[2]} but {value} in {name}")
        files.extend(part.files)
    for path, (value, origin, _) in included.items():
        facts[path] = value
        origins[path] = origin
    for path, value in own.items():
        facts[path] = value
        origins[path] = reference
    _check_clashes(facts, origins)
    return _Composed(facts, origins, list(dict.fromkeys(files)))


def _take(own: dict[str, str], key: str) -> str | None:
    """Removes the reserved key `key` from a file's facts, returning its text; a mapping under it is a problem."""
    if any(path.startswith(f"{key}.") for path in own):
        raise _Problem(f"{key}: must be a reference, not a mapping")
    return own.pop(key, None)


def _reach(directory: Path, keyword: str, reference: str, stack: list[str]) -> _Composed:
    """Composes the spec `reference` that a file names under `keyword`, wrapping its problem with both."""
    if reference in stack:
        raise _Problem(f"{keyword} {reference}: cycle: {' -> '.join(stack)} -> {reference}")
    file = directory / f"{reference}{EXTENSION}"
    if not file.exists():
        raise _Problem(f"{keyword} {reference}: no such spec")
    stack.append(reference)
    try:
        return _compose(directory, reference, file, stack)
    except _Problem as e:
        raise _Problem(f"{keyword} {reference}: {e}") from None
    finally:
        stack.pop()


def _check_clashes(facts: Mapping[str, str], origins: Mapping[str, str]) -> None:
    """Fails if a path is a fact in one file and a group in another (`led` and `led.model`), naming the first such
    fact, in sorted order, and the first fact under it."""
    paths = sorted(facts)
    for path in paths:
        prefix = f"{path}."
        at = bisect_left(paths, prefix)
        if at < len(paths) and paths[at].startswith(prefix):
            raise _Problem(f"{path} is a fact in {origins[path]} and a group in {origins[paths[at]]}")


def _at(path: str, message: str) -> _Problem:
    """`message`, prefixed by `path` unless it is the top level."""
    return _Problem(f"{path}: {message}" if path else message)


def _join(parent: str, key: str) -> str:
    """`parent.key`, or `key` at the top level."""
    return f"{parent}.{key}" if parent else key


_MAX_DEPTH = 64
"""How deep mappings can nest; the top level is the first."""

_FORBIDDEN = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff\ufffe\uffff]")
"""The characters the text can't have anywhere, once the byte order mark at its start and the line endings are gone."""

_SURROGATE = re.compile(r"[\ud800-\udfff]")
"""A lone surrogate, which only an escape can write."""

_BLOCK_STYLES = frozenset({"|", ">"})
"""The styles of a block scalar."""

_QUOTED_STYLES = frozenset({"'", '"'})
"""The styles of a quoted scalar."""


def _checked_text(text: str) -> str:
    """`text` without its byte order mark, once every line passes the checks made before parsing: no forbidden
    characters, no directives and no document end markers. The first problem, in file order, is the error."""
    text = text.removeprefix("\ufeff")
    lines = text.split("\n")
    for number, line in enumerate(lines, 1):
        if number < len(lines):
            line = line.removesuffix("\r")
        if bad := _FORBIDDEN.search(line):
            where = f"line {number}, column {bad.start() + 1}"
            if bad.group() == "\t":
                raise _Problem(f"{where}: tabs aren't allowed")
            raise _Problem(f"{where}: character U+{ord(bad.group()):04X} isn't allowed")
        if line.startswith("%"):
            raise _Problem(f"line {number}: directives aren't allowed")
        if line == "..." or line.startswith("... "):
            raise _Problem(f"line {number}: document end markers aren't allowed")
    return text


def _check_node(path: str, event: yaml.NodeEvent, depth: int) -> None:
    """Fails if a node at `path` has an anchor or a tag, is written in a way the format forbids (a block scalar, a
    scalar that spans lines, a flow mapping), or is a mapping at `depth` deeper than the limit."""
    if event.anchor is not None:
        raise _at(path, "anchors and aliases aren't allowed")
    if getattr(event, "tag", None) is not None:
        raise _at(path, "tags aren't allowed")
    if isinstance(event, yaml.ScalarEvent):
        if event.style in _BLOCK_STYLES:
            raise _at(path, "block scalars aren't allowed")
        if event.start_mark and event.end_mark and event.start_mark.line != event.end_mark.line:
            raise _at(path, "values that span lines aren't allowed")
    elif isinstance(event, yaml.MappingStartEvent):
        if event.flow_style:
            raise _at(path, "flow mappings aren't allowed")
        if depth > _MAX_DEPTH:
            raise _at(path, f"mappings nested more than {_MAX_DEPTH} deep aren't allowed")


def _flatten(text: str) -> dict[str, str]:
    """Reads `text` into its facts, by path, from the parser's events rather than a loaded tree, so every value stays
    the text written in the file and every construct the format forbids is seen before anything resolves it."""
    reader = _Reader(_checked_text(text))
    reader.document()
    return reader.facts


def _invalid(line: int, column: int, problem: str) -> _Problem:
    """`invalid YAML` at a line and column counted from 0, as the parser's own errors read."""
    return _Problem(f"invalid YAML at line {line + 1}, column {column + 1}: {problem}")


class _Reader:
    """The parser's events, and the facts read so far."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.events: Iterator[yaml.Event] = yaml.parse(text, Loader=yaml.SafeLoader)
        self.facts: dict[str, str] = {}

    def next(self) -> yaml.Event:
        """The next event, or the parser's error, with where it happened. Two scalars the Rust crate's parser rejects
        are rejected here too: one with a lone surrogate (from an escape), and a quoted one followed directly by `#`.
        """
        try:
            event = next(self.events, None) or yaml.StreamEndEvent()
        except yaml.MarkedYAMLError as e:
            mark = e.problem_mark or e.context_mark
            where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
            raise _Problem(f"invalid YAML{where}: {e.problem or e.context}") from None
        except yaml.reader.ReaderError as e:
            line = self.text.count("\n", 0, e.position) + 1
            column = e.position - (self.text.rfind("\n", 0, e.position) + 1) + 1
            raise _Problem(f"invalid YAML at line {line}, column {column}: {e.reason}") from None
        except yaml.YAMLError as e:
            raise _Problem(f"invalid YAML: {e}") from None
        except Exception as e:  # the parser's own failure on odd input: a bad escape's ValueError
            raise _Problem(f"invalid YAML: {e}") from None
        if isinstance(event, yaml.ScalarEvent) and (start := event.start_mark) and (end := event.end_mark):
            if _SURROGATE.search(event.value):
                raise _invalid(start.line, start.column, "found a lone surrogate in an escape")
            if event.style in _QUOTED_STYLES and self.text[end.index : end.index + 1] == "#":
                raise _invalid(end.line, end.column, "found a comment without a space before it")
        return event

    def document(self) -> None:
        """The whole stream: one document whose top level is a mapping."""
        event = self.next()
        if isinstance(event, yaml.StreamStartEvent):
            event = self.next()
        if not isinstance(event, yaml.DocumentStartEvent):
            raise _Problem("the top level must be a mapping")
        event = self.next()
        if isinstance(event, yaml.AliasEvent):
            raise _Problem("anchors and aliases aren't allowed")
        if isinstance(event, yaml.NodeEvent):
            _check_node("", event, 1)
        if not isinstance(event, yaml.MappingStartEvent):
            raise _Problem("the top level must be a mapping")
        self.mapping("", 1)
        while True:
            event = self.next()
            if isinstance(event, yaml.StreamEndEvent):
                return
            if isinstance(event, yaml.DocumentStartEvent):
                raise _Problem("several documents aren't allowed")
            if not isinstance(event, yaml.DocumentEndEvent):
                raise _Problem("the top level must be a mapping")

    def mapping(self, path: str, depth: int) -> None:
        """The entries of a mapping at `path`, `depth` deep, after its start, up to and including its end."""
        keys: set[str] = set()
        while True:
            event = self.next()
            if isinstance(event, yaml.MappingEndEvent):
                return
            if isinstance(event, yaml.AliasEvent):
                raise _at(path, "anchors and aliases aren't allowed")
            if isinstance(event, yaml.NodeEvent):
                _check_node(path, event, depth + 1)
            if not isinstance(event, yaml.ScalarEvent):
                raise _at(path, "a key must be text")
            key = event.value
            if key == "<<":
                raise _at(path, "merge keys aren't allowed")
            if not is_key(key):
                raise _at(path, f'invalid key "{key}"')
            full = _join(path, key)
            if key in keys:
                raise _at(full, "duplicate key")
            keys.add(key)
            self.value(full, depth + 1)

    def value(self, path: str, depth: int) -> None:
        """The value at `path`, `depth` deep if it is a mapping: a fact, or a mapping of more."""
        event = self.next()
        if isinstance(event, yaml.AliasEvent):
            raise _at(path, "anchors and aliases aren't allowed")
        if isinstance(event, yaml.NodeEvent):
            _check_node(path, event, depth)
        if isinstance(event, yaml.ScalarEvent):
            if event.value in _NULL_TEXTS:
                raise _at(path, "empty or null value")
            self.facts[path] = event.value
        elif isinstance(event, yaml.SequenceStartEvent):
            raise _at(path, "lists aren't allowed")
        elif isinstance(event, yaml.MappingStartEvent):
            self.mapping(path, depth)
        else:
            raise _at(path, "a value must be text or a mapping")
