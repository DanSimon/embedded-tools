"""Tests for the inventory: its rules, spec and tag lookups, upgrades and the read-only empty view."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from probectl import Bench, BenchError, Inventory, NotFound, inventory
from probectl.inventory import BASE_SCHEMA, REVISION, SCHEMA_VERSION


def test_probe_rules(bench: Bench) -> None:
    inv = bench.inventory
    with pytest.raises(BenchError, match="names no serial"):
        inv.add_probe("p", "1209:000a")
    with pytest.raises(BenchError, match="names an interface"):
        inv.add_probe("p", "1209:000a-2:SER")
    with pytest.raises(BenchError, match="invalid probe name"):
        inv.add_probe("p.1", "1209:000a:SER")
    probe = inv.add_probe("p", "1209:000A:SER", ports=4)
    assert probe.selector == "1209:000a:SER"
    with pytest.raises(BenchError, match="already has selector"):
        inv.add_probe("q", "1209:000a:SER")
    with pytest.raises(BenchError, match="already exists"):
        inv.add_probe("p", "1209:000a:OTHER")


def test_board_rules(bench: Bench) -> None:
    inv = bench.inventory
    inv.add_probe("p", "1209:0001:SER", ports=2)
    inv.add_board("a", "nRF52833_xxAA", device_id="0xAB CD")
    assert inv.board("a").device_id == "abcd"
    with pytest.raises(BenchError, match="already has device ID abcd"):
        inv.add_board("b", "nRF52833_xxAA", device_id="abcd")
    with pytest.raises(BenchError, match="not a hex device ID"):
        inv.add_board("b", "nRF52833_xxAA", device_id="xyz")
    with pytest.raises(BenchError, match="ports 0-1, not 2"):
        bench.place("a", "p", 2)
    with pytest.raises(NotFound):
        bench.place("nope", "p", 0)


def test_one_board_per_port_and_port_per_board(bench: Bench) -> None:
    inv = bench.inventory
    inv.add_probe("p", "1209:0001:SER", ports=2)
    inv.add_board("a", "nRF52833_xxAA")
    inv.add_board("b", "nRF52833_xxAA")
    assert bench.place("a", "p", 0) is None
    displaced = bench.place("b", "p", 0)
    assert displaced is not None and displaced.name == "a"
    assert inv.board("a").placement is None
    bench.place("b", "p", 1)
    assert inv.board_at("p", 0) is None
    placement = inv.board("b").placement
    assert placement is not None and placement.port_name == "p.1"


def test_ports_cant_shrink_under_a_board(bench: Bench) -> None:
    inv = bench.inventory
    inv.add_probe("p", "1209:0001:SER", ports=4)
    bench.add_board("a", "nRF52833_xxAA", at=("p", 3))
    with pytest.raises(BenchError, match=r"p\.3 has board a"):
        inv.set_probe("p", ports=2)
    bench.unplace("a")
    assert inv.set_probe("p", ports=2).ports == 2


def _profiles(inv: Inventory) -> set[tuple[str, str, str, str]]:
    """The `profiles` rows that probectl 0.1.0 reads."""
    rows = inv._conn.execute("SELECT kind, owner, project, label FROM profiles")
    return {(r["kind"], r["owner"], r["project"], r["label"]) for r in rows}


def test_removing_probe_unplaces_its_boards(bench: Bench) -> None:
    inv = bench.inventory
    inv.add_probe("p", "1209:0001:SER", ports=2, tags={"dut"})
    inv._conn.execute("INSERT INTO profiles VALUES ('probe', 'p', 'esp32-swd', 'dut')")
    bench.add_board("a", "nRF52833_xxAA", at=("p", 0), spec="dk52", tags={"ci"})
    bench.remove_probe("p")
    assert inv.board("a").placement is None
    assert (inv.board("a").spec, inv.board("a").tags) == ("dk52", {"ci"})
    inv.add_probe("p", "1209:0001:SER")
    assert inv.probe("p").tags == frozenset()  # the old probe's tags went with it
    assert _profiles(inv) == {("board", "a", "boardspec", "dk52")}  # and so did its labels


def test_specs_tags_and_lookup(bench: Bench) -> None:
    inv = bench.inventory
    inv.add_probe("swd4", "1209:0001:SER", ports=4)
    inv.add_probe("hand", "1366:0101:J1", manual=True, tags={"hand"})
    inv.add_probe("dut", "1366:0101:J2", tags={"dut", "esp32"})
    bench.add_board("b", "nRF54L15", at=("swd4", 2), spec="dk54", tags={"ci", "erase"})
    bench.add_board("a", "nRF54L15", at=("swd4", 1), spec="dk54", tags={"ci"})
    bench.add_board("h", "nRF54L15", at=("hand", 0), spec="dk54", tags={"ci"})
    bench.add_board("drawer", "nRF54L15", spec="dk54", tags={"ci"})
    bench.add_board("bare", "nRF54L15", at=("swd4", 0))
    # Not on the manual probe, nor unplaced.
    assert [b.name for b in inv.find_boards("dk54")] == ["a", "b"]
    assert [b.name for b in inv.find_boards("dk54", {"erase"})] == ["b"]
    assert [b.name for b in inv.find_boards(tags={"ci"})] == ["a", "b"]
    assert [b.name for b in inv.find_boards()] == ["a", "b", "bare"]
    assert inv.find_boards("dk52") == []
    assert [p.name for p in inv.find_probes({"dut"})] == ["dut"]
    assert [p.name for p in inv.find_probes({"dut", "esp32"})] == ["dut"]
    assert inv.find_probes({"dut", "other"}) == []
    assert inv.find_probes({"hand"}) == []  # manual probes are never found by tag
    board = inv.set_board("b", add_tags={"new"}, remove_tags={"erase", "never-had"})
    assert board.tags == {"ci", "new"}
    assert inv.set_probe("dut", remove_tags={"esp32"}).tags == {"dut"}
    with pytest.raises(BenchError, match="invalid tag"):
        inv.set_board("b", add_tags={"has space"})
    with pytest.raises(BenchError, match="invalid spec name"):
        inv.set_board("b", spec="has space")


def test_spec_is_kept_as_a_label_for_older_clients(bench: Bench) -> None:
    """Setting a board's spec writes its `boardspec=` label, and clearing it deletes the label."""
    inv = bench.inventory
    inv.add_board("a", "nRF54L15", spec="dk54")
    inv._conn.execute("INSERT INTO profiles VALUES ('board', 'a', 'acme', 'nrf54l15')")
    assert _profiles(inv) == {("board", "a", "boardspec", "dk54"), ("board", "a", "acme", "nrf54l15")}
    inv.set_board("a", spec="dk54b")
    assert _profiles(inv) == {("board", "a", "boardspec", "dk54b"), ("board", "a", "acme", "nrf54l15")}
    assert inv.set_board("a", spec=None).spec is None
    assert _profiles(inv) == {("board", "a", "acme", "nrf54l15")}
    inv.set_board("a", description="untouched spec")
    assert inv.board("a").spec is None


def test_rename_and_remove_keep_labels_in_step(bench: Bench) -> None:
    """Renaming a board moves its tags and its labels, and removing it deletes both."""
    inv = bench.inventory
    inv.add_board("a", "nRF54L15", spec="dk54", tags={"ci"})
    inv._conn.execute("INSERT INTO profiles VALUES ('board', 'a', 'acme', 'nrf54l15')")
    board = inv.rename_board("a", "b")
    assert (board.spec, board.tags) == ("dk54", {"ci"})
    assert _profiles(inv) == {("board", "b", "boardspec", "dk54"), ("board", "b", "acme", "nrf54l15")}
    inv.remove_board("b")
    assert _profiles(inv) == set()
    assert inv._conn.execute("SELECT count(*) FROM board_tags").fetchone()[0] == 0


def test_rename_board_keeps_spec_and_placement(bench: Bench) -> None:
    inv = bench.inventory
    inv.add_probe("swd4", "1209:0001:SER", ports=4)
    bench.add_board("old", "nRF52833_xxAA", at=("swd4", 3), device_id="12", spec="dk52")
    bench.add_board("taken", "nRF54L15")
    with pytest.raises(BenchError, match="board taken already exists"):
        inv.rename_board("old", "taken")
    with pytest.raises(BenchError, match="invalid board name"):
        inv.rename_board("old", "a.b")
    board = inv.rename_board("old", "new")
    assert board.spec == "dk52" and board.device_id == "12"
    assert board.placement is not None and board.placement.port_name == "swd4.3"
    assert [b.name for b in inv.boards()] == ["new", "taken"]
    with pytest.raises(NotFound):
        inv.board("old")


def test_missing_inventory_reads_as_empty(tmp_path: Path) -> None:
    path = tmp_path / "nothing" / "bench.db"
    inv = Inventory(path, create=False)
    assert inv.probes() == [] and inv.boards() == []
    with pytest.raises(BenchError, match="no inventory"):
        inv.add_probe("p", "1209:0001:SER")
    assert not path.exists()


def _user_version(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def _set_user_version(path: Path, version: int, *statements: str) -> None:
    conn = sqlite3.connect(path, isolation_level=None)
    for statement in statements:
        conn.execute(statement)
    conn.execute(f"PRAGMA user_version = {version}")
    conn.close()


def test_new_database_schema(tmp_path: Path) -> None:
    path = tmp_path / "bench.db"
    Inventory(path).close()
    assert _user_version(path) == SCHEMA_VERSION == 3
    conn = sqlite3.connect(path)
    columns = [row[1] for row in conn.execute("PRAGMA table_info(boards)")]
    conn.close()
    # The same columns, in the same order, as a database upgraded from revision 2 has.
    assert columns == ["name", "chip", "dpidr", "device_id", "description", "device_code", "flash_kb", "spec"]


def test_revision_2_is_upgraded(tmp_path: Path) -> None:
    """A revision-2 database gets its specs from its `boardspec=` labels, empty tag tables, and its labels kept."""
    path = tmp_path / "bench.db"
    labels = [
        ("board", "a", "boardspec", "dk54"),
        ("board", "a", "acme", "nrf54l15"),
        ("board", "b", "acme", "nrf52833"),
        ("probe", "p", "esp32-swd", "dut"),
    ]
    conn = sqlite3.connect(path, isolation_level=None)
    for statement in BASE_SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)
    conn.execute("INSERT INTO probes (name, selector) VALUES ('p', '1209:0001:SER')")
    conn.execute("INSERT INTO boards (name, chip) VALUES ('a', 'nRF54L15'), ('b', 'nRF52833_xxAA')")
    conn.executemany("INSERT INTO profiles VALUES (?, ?, ?, ?)", labels)
    conn.execute("PRAGMA user_version = 2")
    conn.close()
    inv = Inventory(path)
    assert {b.name: b.spec for b in inv.boards()} == {"a": "dk54", "b": None}
    assert all(b.tags == frozenset() for b in inv.boards()) and inv.probe("p").tags == frozenset()
    assert _profiles(inv) == set(labels)
    inv.close()
    assert _user_version(path) == 3


def test_later_revision_still_works(tmp_path: Path) -> None:
    path = tmp_path / "bench.db"
    Inventory(path).close()
    _set_user_version(
        path,
        REVISION + 1,
        "ALTER TABLE boards ADD COLUMN color TEXT",
        "ALTER TABLE probes ADD COLUMN firmware TEXT",
        "CREATE TABLE notes (board TEXT REFERENCES boards ON DELETE CASCADE ON UPDATE CASCADE, text TEXT)",
    )
    inv = Inventory(path)
    inv.add_probe("p", "1209:0001:SER", ports=2)
    inv.set_probe("p", description="the probe")
    inv.add_board("a", "nRF52833_xxAA", device_id="0123456789abcdef")
    inv._conn.execute("INSERT INTO notes (board, text) VALUES ('a', 'note')")
    inv.set_board("a", description="a board", flash_kb=512)
    inv.place("a", "p", 1)
    inv.rename_board("a", "b")
    board = inv.board("b")
    assert board.placement is not None and board.placement.port_name == "p.1" and board.flash_kb == 512
    assert inv._conn.execute("SELECT board FROM notes").fetchone()[0] == "b"
    inv.unplace("b")
    inv.remove_board("b")
    inv.remove_probe("p")
    assert inv._conn.execute("SELECT count(*) FROM notes").fetchone()[0] == 0
    inv.close()
    assert _user_version(path) == REVISION + 1


@pytest.mark.parametrize(
    ("version", "message"),
    [
        (1003, "schema format 1, newer than this probectl's"),
        (1, "from before probectl's first release"),
    ],
)
def test_refused_versions(tmp_path: Path, version: int, message: str) -> None:
    path = tmp_path / "bench.db"
    Inventory(path).close()
    _set_user_version(path, version)
    with pytest.raises(BenchError, match=message):
        Inventory(path)
    assert _user_version(path) == version


def test_older_format_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "bench.db"
    Inventory(path).close()
    monkeypatch.setattr(inventory, "FORMAT", 1)
    monkeypatch.setattr(inventory, "SCHEMA_VERSION", 1003)
    with pytest.raises(BenchError, match=r"older than this probectl's .*`probectl migrate`"):
        Inventory(path)
    assert _user_version(path) == SCHEMA_VERSION


def test_older_revision_is_upgraded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "bench.db"
    Inventory(path).add_board("a", "nRF52833_xxAA")
    migrations = [*inventory.MIGRATIONS, "ALTER TABLE boards ADD COLUMN color TEXT"]
    monkeypatch.setattr(inventory, "MIGRATIONS", migrations)
    monkeypatch.setattr(inventory, "REVISION", REVISION + 1)
    monkeypatch.setattr(inventory, "SCHEMA_VERSION", REVISION + 1)
    inv = Inventory(path)
    assert [b.name for b in inv.boards()] == ["a"]
    assert "color" in [row[1] for row in inv._conn.execute("PRAGMA table_info(boards)")]
    inv.close()
    assert _user_version(path) == REVISION + 1


def test_new_database_gets_every_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A new database is the base schema plus every additive step, at the current revision."""
    migrations = [*inventory.MIGRATIONS, "ALTER TABLE boards ADD COLUMN color TEXT"]
    monkeypatch.setattr(inventory, "MIGRATIONS", migrations)
    monkeypatch.setattr(inventory, "REVISION", REVISION + 1)
    monkeypatch.setattr(inventory, "SCHEMA_VERSION", REVISION + 1)
    path = tmp_path / "bench.db"
    inv = Inventory(path)
    assert {"spec", "color"} <= {row[1] for row in inv._conn.execute("PRAGMA table_info(boards)")}
    inv.close()
    assert _user_version(path) == REVISION + 1


def test_current_database_opens_during_a_write(tmp_path: Path) -> None:
    path = tmp_path / "bench.db"
    Inventory(path).add_board("a", "nRF52833_xxAA")
    writer = sqlite3.connect(path, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        inv = Inventory(path)
        assert [b.name for b in inv.boards()] == ["a"]
        inv.close()
        # A write lock would have waited out the 10 s busy timeout.
        assert time.monotonic() - started < 5
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_concurrent_writers(tmp_path: Path) -> None:
    path = tmp_path / "bench.db"
    one, two = Inventory(path), Inventory(path)
    one.add_probe("p", "1209:0001:SER", ports=2)
    two.add_board("a", "nRF52833_xxAA")
    assert [b.name for b in one.boards()] == ["a"]
    assert [p.name for p in two.probes()] == ["p"]
