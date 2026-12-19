"""The bench inventory: a SQLite database of probes, boards, where each board is placed, boards' specs, and tags.

This layer only reads and writes the database and enforces its rules. Taking leases around placement changes is
`Bench`'s job.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from probectl.errors import BenchError, NotFound
from probectl.paths import db_path
from probectl.probe_rs import Selector, normalize_device_id

#: What a probe or board name may contain. Names become lock names (`port/<probe>.<n>`), so no dots.
NAME_RE = re.compile(r"[A-Za-z0-9_+\-]+")
#: What a tag may contain.
TAG_RE = re.compile(r"[A-Za-z0-9_.+\-]+")
#: What a spec name may contain: boardspec's rule for a spec's name.
SPEC_RE = re.compile(r"[A-Za-z0-9_.+\-]+")
#: The `profiles` project whose label holds a board's spec, for probectl 0.1.0 clients (see `MIGRATIONS`).
SPEC_PROJECT = "boardspec"

#: The schema's format. Every probectl of the same format can read and write a database of that format, whatever
#: its revision. A change that older probectl versions can't work with starts a new format, and is never applied on
#: open: the database is refused until the user runs an explicit migration.
FORMAT = 0
#: The revision the base schema creates. Version 1 came before the first release and is refused.
BASE_REVISION = 2
#: The base schema, at `BASE_REVISION`.
BASE_SCHEMA = """
CREATE TABLE probes (
  name        TEXT PRIMARY KEY,
  selector    TEXT NOT NULL UNIQUE,
  ports       INTEGER NOT NULL DEFAULT 1,
  manual      INTEGER NOT NULL DEFAULT 0,
  description TEXT
);
CREATE TABLE boards (
  name        TEXT PRIMARY KEY,
  chip        TEXT NOT NULL,
  dpidr       INTEGER,
  device_id   TEXT UNIQUE,
  description TEXT,
  device_code INTEGER,
  flash_kb    INTEGER
);
CREATE TABLE placements (
  board       TEXT PRIMARY KEY REFERENCES boards ON DELETE CASCADE ON UPDATE CASCADE,
  probe       TEXT NOT NULL REFERENCES probes ON DELETE CASCADE ON UPDATE CASCADE,
  port        INTEGER NOT NULL,
  placed_at   TEXT NOT NULL,
  verified_at TEXT,
  UNIQUE (probe, port)
);
CREATE TABLE profiles (
  kind    TEXT NOT NULL CHECK (kind IN ('board', 'probe')),
  owner   TEXT NOT NULL,
  project TEXT NOT NULL,
  label   TEXT NOT NULL,
  PRIMARY KEY (kind, owner, project)
);
"""
#: Revision 3: a board's spec, and tags on boards and probes. A board's spec starts as its `boardspec=` label.
SPECS_AND_TAGS = f"""
ALTER TABLE boards ADD COLUMN spec TEXT;
CREATE TABLE board_tags (
  board TEXT NOT NULL REFERENCES boards ON DELETE CASCADE ON UPDATE CASCADE,
  tag   TEXT NOT NULL,
  PRIMARY KEY (board, tag)
);
CREATE TABLE probe_tags (
  probe TEXT NOT NULL REFERENCES probes ON DELETE CASCADE ON UPDATE CASCADE,
  tag   TEXT NOT NULL,
  PRIMARY KEY (probe, tag)
);
UPDATE boards SET spec = (SELECT label FROM profiles
  WHERE kind = 'board' AND owner = boards.name AND project = '{SPEC_PROJECT}');
"""
#: Additive steps within the format: `MIGRATIONS[i]` takes revision `BASE_REVISION + i` to the next. probectl applies
#: them on open, and versions that predate a step must keep working on the result, so a step only adds:
#:
#: - no new constraint (`NOT NULL`, `UNIQUE`, `CHECK`, a trigger) on a table older versions write;
#: - a new column means "unknown" when NULL, and never depends on another column, since older versions won't keep it
#:   up to date;
#: - a new table that refers to a board or probe uses `REFERENCES … ON DELETE CASCADE ON UPDATE CASCADE`, so an older
#:   version's rename or removal carries over.
#:
#: Code reads columns by name and names the columns it inserts, so it tolerates what a later revision adds.
#:
#: probectl 0.1.0 reads labels from the `profiles` table, which this code doesn't read. It keeps the rows that 0.1.0
#: relies on right: a board's spec as its `boardspec=` label, and an owner's rows through renames and removals.
MIGRATIONS: list[str] = [SPECS_AND_TAGS]
#: The revision this code writes.
REVISION = BASE_REVISION + len(MIGRATIONS)
#: How a format and revision are stored in SQLite's `user_version`: `format * VERSION_BASE + revision`.
VERSION_BASE = 1000
#: The `user_version` this code writes.
SCHEMA_VERSION = FORMAT * VERSION_BASE + REVISION


class _Unset:
    def __repr__(self) -> str:
        return "UNSET"


#: Default for edit arguments: leave the field as it is.
UNSET: Any = _Unset()


def now() -> str:
    """The current local time, as stored in the inventory."""
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def check_name(kind: str, name: str) -> str:
    """Return `name` if it's a valid probe or board name, else raise `BenchError`."""
    if not NAME_RE.fullmatch(name):
        raise BenchError(f"invalid {kind} name {name!r}: use letters, digits and _+-")
    return name


def check_tags(tags: Iterable[str]) -> frozenset[str]:
    """Return `tags` as a set if each is a valid tag, else raise `BenchError`."""
    found = frozenset(tags)
    for tag in sorted(found):
        if not TAG_RE.fullmatch(tag):
            raise BenchError(f"invalid tag {tag!r}: use letters, digits and _.+-")
    return found


def check_spec(spec: str) -> str:
    """Return `spec` if it's a valid spec name, else raise `BenchError`."""
    if not SPEC_RE.fullmatch(spec):
        raise BenchError(f"invalid spec name {spec!r}: use letters, digits and _.+-")
    return spec


def port_name(probe: str, port: int) -> str:
    """The name of a probe port, as shown and locked: `swd4.0`."""
    return f"{probe}.{port}"


def port_lock(probe: str, port: int) -> str:
    """The lock name of a probe port: `port/swd4.0`."""
    return f"port/{port_name(probe, port)}"


def parse_port(text: str) -> tuple[str, int | None]:
    """Parse `PROBE.N` (or a bare `PROBE`) into the probe name and port number."""
    probe, sep, number = text.rpartition(".")
    if not sep:
        return check_name("probe", text), None
    if not number.isdigit():
        raise BenchError(f"invalid port {text!r}: expected PROBE.N, such as swd4.0")
    return check_name("probe", probe), int(number)


@dataclass(frozen=True)
class Probe:
    """A debug probe in the inventory."""

    name: str
    #: `VID:PID:SERIAL`, without an interface number.
    selector: str
    ports: int
    #: Only used when named, never found by tag.
    manual: bool
    description: str = ""
    tags: frozenset[str] = field(default_factory=frozenset)

    def port_name(self, port: int) -> str:
        """`swd4.0` for port 0."""
        return port_name(self.name, port)


@dataclass(frozen=True)
class Placement:
    """Where a board is: a probe port, since when, and when scan last saw it there by device ID."""

    probe: str
    port: int
    placed_at: str
    verified_at: str | None = None

    @property
    def port_name(self) -> str:
        """`swd4.0`."""
        return port_name(self.probe, self.port)

    @property
    def lock(self) -> str:
        """`port/swd4.0`."""
        return port_lock(self.probe, self.port)


@dataclass(frozen=True)
class Board:
    """A physical target board in the inventory, placed on a port or not."""

    name: str
    #: probe-rs chip name.
    chip: str
    dpidr: int | None = None
    #: The chip's unique ID, lowercase hex.
    device_id: str | None = None
    description: str = ""
    placement: Placement | None = None
    #: What scan read: the vendor's device code (ROM-table part number) and the flash size in KB.
    device_code: int | None = None
    flash_kb: int | None = None
    #: The name of the board's spec: what kind of board it is.
    spec: str | None = None
    tags: frozenset[str] = field(default_factory=frozenset)


def _connect(path: Path | None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path) if path else ":memory:", timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if path:
        conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


class Inventory:
    """An open inventory database."""

    def __init__(self, path: Path | None = None, *, create: bool = True) -> None:
        """Open the inventory at `path` (default `db_path()`), creating it or applying the additive upgrades it lacks.

        With `create=False` and no database there, the inventory is empty and read-only, and nothing is written.
        """
        self.path = path or db_path()
        self.ephemeral = not create and not self.path.exists()
        if not self.ephemeral:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = _connect(None if self.ephemeral else self.path)
        self._upgrade()

    def close(self) -> None:
        """Close the database."""
        self._conn.close()

    def _upgrade(self) -> None:
        # Reading the version takes no lock, so opening a current database waits for no writer.
        if not self._needs_upgrade(self._version()):
            return
        with self._write(check_ephemeral=False):
            version = self._version()
            if not self._needs_upgrade(version):
                return
            revision = version % VERSION_BASE
            steps = [BASE_SCHEMA, *MIGRATIONS] if version == 0 else MIGRATIONS[revision - BASE_REVISION :]
            for step in steps:
                for statement in step.split(";"):
                    if statement.strip():
                        self._conn.execute(statement)
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _version(self) -> int:
        return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def _needs_upgrade(self, version: int) -> bool:
        """Whether this probectl must upgrade a database at `version`; raises `BenchError` if it can't open it."""
        if version == 0:
            return True
        found, revision = divmod(version, VERSION_BASE)
        if found > FORMAT:
            raise BenchError(
                f"{self.path} has schema format {found}, newer than this probectl's ({FORMAT}): upgrade probectl"
            )
        if found < FORMAT:
            raise BenchError(
                f"{self.path} has schema format {found}, older than this probectl's ({FORMAT}): "
                "upgrade every probectl that uses it, then run `probectl migrate`"
            )
        if revision < BASE_REVISION:
            raise BenchError(
                f"{self.path} has schema version {version}, from before probectl's first release: "
                "remove it and add the probes and boards again"
            )
        return revision < REVISION

    @contextmanager
    def _write(self, *, check_ephemeral: bool = True) -> Iterator[sqlite3.Connection]:
        if check_ephemeral and self.ephemeral:
            raise BenchError(f"no inventory at {self.path}; create it with `probectl probe add`")
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    # Reads

    def _tags(self, kind: str) -> dict[str, frozenset[str]]:
        found: dict[str, set[str]] = {}
        for row in self._conn.execute(f"SELECT {kind} AS owner, tag FROM {kind}_tags"):
            found.setdefault(row["owner"], set()).add(row["tag"])
        return {owner: frozenset(tags) for owner, tags in found.items()}

    def probes(self) -> list[Probe]:
        """Every probe, by name."""
        tags = self._tags("probe")
        return [
            Probe(
                r["name"],
                r["selector"],
                r["ports"],
                bool(r["manual"]),
                r["description"] or "",
                tags.get(r["name"], frozenset()),
            )
            for r in self._conn.execute("SELECT * FROM probes ORDER BY name")
        ]

    def probe(self, name: str) -> Probe:
        """The probe called `name`, or `NotFound`."""
        for probe in self.probes():
            if probe.name == name:
                return probe
        raise NotFound(f"no probe {name} in the inventory")

    def port(self, text: str) -> tuple[str, int]:
        """Return the probe and port number `text` names: `PROBE.N`, or a bare `PROBE` that has one port.

        Raises `NotFound` for an unknown probe, and `BenchError` for a bare name of a probe with several ports.
        """
        name, port = parse_port(text)
        if port is None:
            probe = self.probe(name)
            if probe.ports != 1:
                raise BenchError(f"probe {name} has {probe.ports} ports: name one, as {name}.0")
            port = 0
        return name, port

    def boards(self) -> list[Board]:
        """Every board, by name, with its placement."""
        tags = self._tags("board")
        rows = self._conn.execute(
            "SELECT b.*, p.probe, p.port, p.placed_at, p.verified_at FROM boards b "
            "LEFT JOIN placements p ON p.board = b.name ORDER BY b.name"
        )
        boards = []
        for r in rows:
            placement = Placement(r["probe"], r["port"], r["placed_at"], r["verified_at"]) if r["probe"] else None
            boards.append(
                Board(
                    r["name"],
                    r["chip"],
                    r["dpidr"],
                    r["device_id"],
                    r["description"] or "",
                    placement,
                    r["device_code"],
                    r["flash_kb"],
                    r["spec"],
                    tags.get(r["name"], frozenset()),
                )
            )
        return boards

    def board(self, name: str) -> Board:
        """The board called `name`, or `NotFound`."""
        for board in self.boards():
            if board.name == name:
                return board
        raise NotFound(f"no board {name} in the inventory")

    def board_at(self, probe: str, port: int) -> Board | None:
        """The board placed on `probe` port `port`, if any."""
        for board in self.boards():
            if board.placement and (board.placement.probe, board.placement.port) == (probe, port):
                return board
        return None

    def board_with_device_id(self, device_id: str) -> Board | None:
        """The board whose recorded device ID is `device_id`, if any."""
        for board in self.boards():
            if board.device_id == device_id:
                return board
        return None

    def find_boards(self, spec: str | None = None, tags: Iterable[str] = ()) -> list[Board]:
        """Placed boards on non-manual probes, by name, with the spec `spec` (when given) and every tag in `tags`."""
        wanted = frozenset(tags)
        manual = {p.name for p in self.probes() if p.manual}
        return [
            b
            for b in self.boards()
            if (spec is None or b.spec == spec)
            and wanted <= b.tags
            and b.placement is not None
            and b.placement.probe not in manual
        ]

    def find_probes(self, tags: Iterable[str]) -> list[Probe]:
        """Non-manual probes with every tag in `tags`, by name."""
        wanted = frozenset(tags)
        return [p for p in self.probes() if not p.manual and wanted <= p.tags]

    # Edits

    def _set_tags(
        self, conn: sqlite3.Connection, kind: str, owner: str, add: Iterable[str], remove: Iterable[str] = ()
    ) -> None:
        for tag in sorted(check_tags(remove)):
            conn.execute(f"DELETE FROM {kind}_tags WHERE {kind} = ? AND tag = ?", (owner, tag))
        for tag in sorted(check_tags(add)):
            conn.execute(f"INSERT OR IGNORE INTO {kind}_tags ({kind}, tag) VALUES (?, ?)", (owner, tag))

    def _set_spec(self, conn: sqlite3.Connection, board: str, spec: str | None) -> None:
        if spec:
            check_spec(spec)
        conn.execute("UPDATE boards SET spec = ? WHERE name = ?", (spec or None, board))
        if spec:
            conn.execute(
                "INSERT INTO profiles (kind, owner, project, label) VALUES ('board', ?, ?, ?) "
                "ON CONFLICT (kind, owner, project) DO UPDATE SET label = excluded.label",
                (board, SPEC_PROJECT, spec),
            )
        else:
            conn.execute(
                "DELETE FROM profiles WHERE kind = 'board' AND owner = ? AND project = ?", (board, SPEC_PROJECT)
            )

    def add_probe(
        self,
        name: str,
        selector: str,
        *,
        ports: int = 1,
        manual: bool = False,
        description: str = "",
        tags: Iterable[str] = (),
    ) -> Probe:
        """Add a probe. Its selector must name a serial, and not include an interface number."""
        check_name("probe", name)
        base = _probe_selector(selector)
        if ports < 1:
            raise BenchError("a probe has at least one port")
        with self._write() as conn:
            if conn.execute("SELECT 1 FROM probes WHERE name = ?", (name,)).fetchone():
                raise BenchError(f"probe {name} already exists")
            other = conn.execute("SELECT name FROM probes WHERE selector = ?", (base,)).fetchone()
            if other:
                raise BenchError(f"probe {other['name']} already has selector {base}")
            conn.execute(
                "INSERT INTO probes (name, selector, ports, manual, description) VALUES (?, ?, ?, ?, ?)",
                (name, base, ports, int(manual), description or None),
            )
            self._set_tags(conn, "probe", name, tags)
        return self.probe(name)

    def set_probe(
        self,
        name: str,
        *,
        selector: str = UNSET,
        ports: int = UNSET,
        manual: bool = UNSET,
        description: str = UNSET,
        add_tags: Iterable[str] = (),
        remove_tags: Iterable[str] = (),
    ) -> Probe:
        """Change a probe's fields, and add and remove tags. A port count can't drop below a port that has a board on
        it."""
        self.probe(name)
        with self._write() as conn:
            if selector is not UNSET:
                base = _probe_selector(selector)
                other = conn.execute(
                    "SELECT name FROM probes WHERE selector = ? AND name != ?", (base, name)
                ).fetchone()
                if other:
                    raise BenchError(f"probe {other['name']} already has selector {base}")
                conn.execute("UPDATE probes SET selector = ? WHERE name = ?", (base, name))
            if ports is not UNSET:
                if ports < 1:
                    raise BenchError("a probe has at least one port")
                row = conn.execute(
                    "SELECT board, port FROM placements WHERE probe = ? AND port >= ? ORDER BY port", (name, ports)
                ).fetchone()
                if row:
                    raise BenchError(f"{port_name(name, row['port'])} has board {row['board']}: unplace it first")
                conn.execute("UPDATE probes SET ports = ? WHERE name = ?", (ports, name))
            if manual is not UNSET:
                conn.execute("UPDATE probes SET manual = ? WHERE name = ?", (int(manual), name))
            if description is not UNSET:
                conn.execute("UPDATE probes SET description = ? WHERE name = ?", (description or None, name))
            self._set_tags(conn, "probe", name, add_tags, remove_tags)
        return self.probe(name)

    def remove_probe(self, name: str) -> None:
        """Remove a probe. Boards placed on it become unplaced."""
        self.probe(name)
        with self._write() as conn:
            conn.execute("DELETE FROM probes WHERE name = ?", (name,))
            conn.execute("DELETE FROM profiles WHERE kind = 'probe' AND owner = ?", (name,))

    def add_board(
        self,
        name: str,
        chip: str,
        *,
        dpidr: int | None = None,
        device_id: str | None = None,
        description: str = "",
        device_code: int | None = None,
        flash_kb: int | None = None,
        spec: str | None = None,
        tags: Iterable[str] = (),
    ) -> Board:
        """Add an unplaced board."""
        check_name("board", name)
        if not chip:
            raise BenchError("a board needs a chip (its probe-rs chip name)")
        with self._write() as conn:
            if conn.execute("SELECT 1 FROM boards WHERE name = ?", (name,)).fetchone():
                raise BenchError(f"board {name} already exists")
            device = self._check_device_id(conn, device_id, name)
            conn.execute(
                "INSERT INTO boards (name, chip, dpidr, device_id, description, device_code, flash_kb) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (name, chip, dpidr, device, description or None, device_code, flash_kb),
            )
            if spec:
                self._set_spec(conn, name, spec)
            self._set_tags(conn, "board", name, tags)
        return self.board(name)

    def _check_device_id(self, conn: sqlite3.Connection, device_id: str | None, board: str) -> str | None:
        if not device_id:
            return None
        try:
            device = normalize_device_id(device_id)
        except ValueError as e:
            raise BenchError(str(e)) from None
        other = conn.execute("SELECT name FROM boards WHERE device_id = ? AND name != ?", (device, board)).fetchone()
        if other:
            raise BenchError(f"board {other['name']} already has device ID {device}")
        return device

    def set_board(
        self,
        name: str,
        *,
        chip: str = UNSET,
        dpidr: int | None = UNSET,
        device_id: str | None = UNSET,
        description: str = UNSET,
        device_code: int | None = UNSET,
        flash_kb: int | None = UNSET,
        spec: str | None = UNSET,
        add_tags: Iterable[str] = (),
        remove_tags: Iterable[str] = (),
    ) -> Board:
        """Change a board's fields (not its placement), and add and remove tags. `device_id=None` and `spec=None`
        clear them."""
        self.board(name)
        with self._write() as conn:
            if chip is not UNSET:
                if not chip:
                    raise BenchError("a board needs a chip (its probe-rs chip name)")
                conn.execute("UPDATE boards SET chip = ? WHERE name = ?", (chip, name))
            for column, value in (("dpidr", dpidr), ("device_code", device_code), ("flash_kb", flash_kb)):
                if value is not UNSET:
                    conn.execute(f"UPDATE boards SET {column} = ? WHERE name = ?", (value, name))
            if device_id is not UNSET:
                conn.execute(
                    "UPDATE boards SET device_id = ? WHERE name = ?",
                    (self._check_device_id(conn, device_id, name), name),
                )
            if description is not UNSET:
                conn.execute("UPDATE boards SET description = ? WHERE name = ?", (description or None, name))
            if spec is not UNSET:
                self._set_spec(conn, name, spec)
            self._set_tags(conn, "board", name, add_tags, remove_tags)
        return self.board(name)

    def rename_board(self, name: str, new: str) -> Board:
        """Rename a board, keeping its fields, tags and placement."""
        check_name("board", new)
        self.board(name)
        if new == name:
            return self.board(name)
        with self._write() as conn:
            if conn.execute("SELECT 1 FROM boards WHERE name = ?", (new,)).fetchone():
                raise BenchError(f"board {new} already exists")
            conn.execute("UPDATE boards SET name = ? WHERE name = ?", (new, name))
            conn.execute("UPDATE profiles SET owner = ? WHERE kind = 'board' AND owner = ?", (new, name))
        return self.board(new)

    def remove_board(self, name: str) -> None:
        """Remove a board, and its placement."""
        self.board(name)
        with self._write() as conn:
            conn.execute("DELETE FROM boards WHERE name = ?", (name,))
            conn.execute("DELETE FROM profiles WHERE kind = 'board' AND owner = ?", (name,))

    def place(self, board: str, probe: str, port: int, *, verified: bool = False) -> Board | None:
        """Place `board` on `probe` port `port`, moving it if it's elsewhere. Returns the board it displaced, if any."""
        self.board(board)
        p = self.probe(probe)
        if not 0 <= port < p.ports:
            raise BenchError(f"probe {probe} has ports 0-{p.ports - 1}, not {port}")
        displaced = self.board_at(probe, port)
        stamp = now()
        with self._write() as conn:
            conn.execute("DELETE FROM placements WHERE (probe = ? AND port = ?) OR board = ?", (probe, port, board))
            conn.execute(
                "INSERT INTO placements (board, probe, port, placed_at, verified_at) VALUES (?, ?, ?, ?, ?)",
                (board, probe, port, stamp, stamp if verified else None),
            )
        return displaced if displaced and displaced.name != board else None

    def unplace(self, board: str) -> None:
        """Take `board` off its port (into the drawer). A board that isn't placed is left alone."""
        self.board(board)
        with self._write() as conn:
            conn.execute("DELETE FROM placements WHERE board = ?", (board,))

    def mark_verified(self, board: str) -> None:
        """Record that scan just saw `board` on its port by device ID."""
        with self._write() as conn:
            conn.execute("UPDATE placements SET verified_at = ? WHERE board = ?", (now(), board))


def _probe_selector(selector: str) -> str:
    try:
        parsed = Selector.parse(selector)
    except ValueError as e:
        raise BenchError(str(e)) from None
    if not parsed.serial:
        raise BenchError(f"selector {selector} names no serial, so it could match another probe of the same model")
    if parsed.interface is not None:
        raise BenchError(
            f"selector {selector} names an interface (-{parsed.interface}): give the probe's, VID:PID:SERIAL"
        )
    return parsed.base
