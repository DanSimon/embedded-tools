"""Tests for the inventory: its rules, profile lookups, upgrades and the read-only empty view."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from probectl import Bench, BenchError, Inventory, NotFound, inventory
from probectl.inventory import SCHEMA_VERSION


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


def test_removing_probe_unplaces_its_boards(bench: Bench) -> None:
    inv = bench.inventory
    inv.add_probe("p", "1209:0001:SER", ports=2, profiles={"esp32-swd": "dut"})
    bench.add_board("a", "nRF52833_xxAA", at=("p", 0), profiles={"acme": "nrf52833"})
    bench.remove_probe("p")
    assert inv.board("a").placement is None
    assert inv.board("a").profiles == {"acme": "nrf52833"}
    inv.add_probe("p", "1209:0001:SER")
    assert inv.probe("p").profiles == {}  # the old probe's labels went with it


def test_profiles_and_lookup(bench: Bench) -> None:
    inv = bench.inventory
    inv.add_probe("swd4", "1209:0001:SER", ports=4)
    inv.add_probe("hand", "1366:0101:J1", manual=True, profiles={"acme": "hand"})
    bench.add_board("b", "nRF54L15", at=("swd4", 2), profiles={"acme": "nrf54l15", "widget": "widget5_1"})
    bench.add_board("a", "nRF54L15", at=("swd4", 1), profiles={"acme": "nrf54l15"})
    bench.add_board("h", "nRF54L15", at=("hand", 0), profiles={"acme": "nrf54l15"})
    bench.add_board("drawer", "nRF54L15", profiles={"acme": "nrf54l15"})
    assert [b.name for b in inv.find_boards("acme", "nrf54l15")] == ["a", "b"]  # not on the manual probe, nor unplaced
    assert [b.name for b in inv.find_boards("widget", "widget5_1")] == ["b"]
    assert inv.find_boards("esp32-swd", "nrf54l15") == []
    assert inv.find_probes("acme", "hand") == []  # manual probes are never found by profile
    inv.set_board("b", profiles={"acme": ""})
    assert inv.board("b").profiles == {"widget": "widget5_1"}
    with pytest.raises(BenchError, match="invalid profile"):
        inv.set_board("b", profiles={"acme": "has space"})


def test_rename_board_keeps_labels_and_placement(bench: Bench) -> None:
    inv = bench.inventory
    inv.add_probe("swd4", "1209:0001:SER", ports=4)
    bench.add_board("old", "nRF52833_xxAA", at=("swd4", 3), device_id="12", profiles={"acme": "nrf52"})
    bench.add_board("taken", "nRF54L15")
    with pytest.raises(BenchError, match="board taken already exists"):
        inv.rename_board("old", "taken")
    with pytest.raises(BenchError, match="invalid board name"):
        inv.rename_board("old", "a.b")
    board = inv.rename_board("old", "new")
    assert board.profiles == {"acme": "nrf52"} and board.device_id == "12"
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
    assert _user_version(path) == SCHEMA_VERSION == 2
    conn = sqlite3.connect(path)
    columns = [row[1] for row in conn.execute("PRAGMA table_info(boards)")]
    conn.close()
    # The same columns, in the same order, as a database upgraded by the pre-release migration has.
    assert columns == ["name", "chip", "dpidr", "device_id", "description", "device_code", "flash_kb"]


def test_later_revision_still_works(tmp_path: Path) -> None:
    path = tmp_path / "bench.db"
    Inventory(path).close()
    _set_user_version(
        path,
        3,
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
    assert _user_version(path) == 3


@pytest.mark.parametrize(
    ("version", "message"),
    [
        (1002, "schema format 1, newer than this probectl's"),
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
    monkeypatch.setattr(inventory, "SCHEMA_VERSION", 1002)
    with pytest.raises(BenchError, match=r"older than this probectl's .*`probectl migrate`"):
        Inventory(path)
    assert _user_version(path) == 2


def test_older_revision_is_upgraded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "bench.db"
    Inventory(path).add_board("a", "nRF52833_xxAA")
    monkeypatch.setattr(inventory, "MIGRATIONS", ["ALTER TABLE boards ADD COLUMN color TEXT"])
    monkeypatch.setattr(inventory, "REVISION", 3)
    monkeypatch.setattr(inventory, "SCHEMA_VERSION", 3)
    inv = Inventory(path)
    assert [b.name for b in inv.boards()] == ["a"]
    assert "color" in [row[1] for row in inv._conn.execute("PRAGMA table_info(boards)")]
    inv.close()
    assert _user_version(path) == 3


def test_new_database_gets_every_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A new database is the base schema plus every additive step, at the current revision."""
    monkeypatch.setattr(inventory, "MIGRATIONS", ["ALTER TABLE boards ADD COLUMN color TEXT"])
    monkeypatch.setattr(inventory, "REVISION", 3)
    monkeypatch.setattr(inventory, "SCHEMA_VERSION", 3)
    path = tmp_path / "bench.db"
    inv = Inventory(path)
    assert "color" in [row[1] for row in inv._conn.execute("PRAGMA table_info(boards)")]
    inv.close()
    assert _user_version(path) == 3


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
