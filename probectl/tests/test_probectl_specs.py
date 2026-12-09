"""Tests for board specs and tags in the CLI: `--spec` and its chip check, `--tag` / `--untag`, and the spec and tags
questions `scan -i` asks about a new board."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import SERIAL, Cli, World
from probectl import Bench


def _spec(directory: Path, name: str, chip: str | None, description: str = "") -> None:
    lines = [f"board:\n  description: {description or name}\n"]
    if chip is not None:
        lines.append(f"probe:\n  chip: {chip}\n")
    (directory / f"{name}.yaml").write_text("".join(lines))


@pytest.fixture
def specs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A specs directory in `$BOARDSPEC_DIR`: two nRF54L15 boards, an nRF52833 board, a spec with no chip, a spec
    that fails to load, and a building block in a subfolder."""
    directory = tmp_path / "specs"
    directory.mkdir()
    _spec(directory, "dk54", "nRF54L15", "nRF54L15 DK")
    _spec(directory, "widget7", "nrf54l15", "Widget, rev 7")
    _spec(directory, "dk52", "nRF52833_xxAA")
    _spec(directory, "anything", None)
    (directory / "broken.yaml").write_text("board: [1, 2]\n")
    (directory / "modules").mkdir()
    _spec(directory / "modules", "module54", "nRF54L15")
    monkeypatch.setenv("BOARDSPEC_DIR", str(directory))
    return directory


def _board(name: str) -> tuple[str | None, frozenset[str]]:
    bench = Bench.open()
    try:
        board = bench.inventory.board(name)
        return board.spec, board.tags
    finally:
        bench.close()


def test_spec_is_checked_against_the_chip(cli: Cli, four_port: Bench, specs: Path) -> None:
    """A spec for another chip is refused; one for the board's chip (in any case), or naming no chip, is stored."""
    code, _, err = cli("board", "set", "dk54-a", "--spec", "dk52")
    assert code == 1 and f"spec dk52 is for a nRF52833_xxAA, not a nRF54L15 ({specs / 'dk52.yaml'})" in err
    assert _board("dk54-a")[0] == "nrf54l15dk"
    assert cli("board", "set", "dk54-a", "--spec", "widget7")[0] == 0
    assert _board("dk54-a")[0] == "widget7"
    assert cli("board", "set", "dk54-a", "--spec", "anything")[0] == 0
    code, _, err = cli("board", "add", "x", "--chip", "nRF52840_xxAA", "--spec", "dk54")
    assert code == 1 and "is for a nRF54L15, not a nRF52840_xxAA" in err
    code, _, err = cli("board", "add", "x", "--chip", "nRF54L15", "--spec", "dk54", "--tag", "ci")
    assert code == 0 and err == "" and _board("x") == ("dk54", {"ci"})


def test_changing_the_chip_checks_the_spec(cli: Cli, four_port: Bench, specs: Path) -> None:
    assert cli("board", "set", "dk54-a", "--spec", "dk54")[0] == 0
    code, _, err = cli("board", "set", "dk54-a", "--chip", "nRF52833_xxAA")
    assert code == 1 and "spec dk54 is for a nRF54L15" in err
    assert cli("board", "set", "dk54-a", "--chip", "nRF52833_xxAA", "--spec", "dk52")[0] == 0
    assert _board("dk54-a")[0] == "dk52"


def test_unchecked_spec_is_stored_with_a_warning(
    cli: Cli, four_port: Bench, specs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, _, err = cli("board", "set", "dk54-a", "--spec", "elsewhere")
    assert code == 0 and f"warning: no spec elsewhere in {specs}: can't check it; stored it anyway" in err
    assert _board("dk54-a")[0] == "elsewhere"
    code, _, err = cli("board", "set", "dk54-a", "--spec", "broken")
    assert code == 0 and "warning: can't check spec broken:" in err
    monkeypatch.delenv("BOARDSPEC_DIR")
    code, _, err = cli("board", "set", "dk52-a", "--spec", "dk52")
    assert code == 0 and "can't check spec dk52: BOARDSPEC_DIR isn't set" in err
    # --spec-dir checks where $BOARDSPEC_DIR doesn't reach.
    code, _, err = cli("board", "set", "dk52-a", "--spec", "dk54", "--spec-dir", str(specs))
    assert code == 1 and "is for a nRF54L15" in err


def test_spec_can_be_cleared(cli: Cli, four_port: Bench) -> None:
    data = json.loads(cli("board", "set", "dk52-a", "--spec", "", "--json")[1])
    assert data["spec"] is None
    assert cli("board", "show", "dk52-a")[0] == 0
    code, _, err = cli("board", "set", "dk52-a", "--spec", "has space")
    assert code == 1 and "invalid spec name" in err and "stored it anyway" not in err


def test_tags_on_boards_and_probes(cli: Cli, four_port: Bench) -> None:
    data = json.loads(cli("board", "set", "dk54-a", "--tag", "erase", "--tag", "slow", "--json")[1])
    assert data["tags"] == ["ci", "erase", "slow"]
    data = json.loads(cli("board", "set", "dk54-a", "--untag", "ci", "--untag", "never", "--json")[1])
    assert data["tags"] == ["erase", "slow"]
    data = json.loads(cli("probe", "set", "swd4", "--tag", "esp32_swd_dut", "--untag", "dut", "--json")[1])
    assert data["tags"] == ["esp32_swd_dut"]
    code, _, err = cli("probe", "set", "swd4", "--tag", "a=b")
    assert code == 1 and "invalid tag 'a=b'" in err
    assert cli("probe", "list")[1].splitlines()[0].endswith("tags esp32_swd_dut")


def _scan_new_board(cli: Cli, world: World, monkeypatch: pytest.MonkeyPatch, answers: str, *args: str) -> str:
    """Scan an unknown nRF54L15 on swd4.2, answering new board, the chip and name defaults, and `answers`."""
    world.target(f"1209:0001-2:{SERIAL}", "nRF54L", [0x999, 0x1])
    code, out, _ = cli("scan", "-i", "swd4.2", *args, stdin=f"n\n\n\n\n{answers}", monkeypatch=monkeypatch)
    assert code == 0, out
    return out


def test_scan_offers_fitting_specs(
    cli: Cli, four_port: Bench, world: World, specs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Several specs fit: they're listed by number, building blocks aren't, and the default is none."""
    out = _scan_new_board(cli, world, monkeypatch, "1\nci\n")
    lines = [line.split(None, 2) for line in out.splitlines()]
    assert ["1)", "dk54", "nRF54L15 DK"] in lines and ["2)", "widget7", "Widget, rev 7"] in lines
    assert "dk52" not in out and "module54" not in out
    assert "Skipped specs that don't load: broken.yaml:" in out
    assert "Spec (number, name, or empty for none): " in out
    assert _board("nrf54l15-1") == ("dk54", {"ci"})
    assert "added new board nrf54l15-1 (dk54): nRF54L15" in " ".join(out.split())


def test_scan_new_board_without_a_spec(
    cli: Cli, four_port: Bench, world: World, specs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scan_new_board(cli, world, monkeypatch, "\n\n")
    assert _board("nrf54l15-1") == (None, frozenset())


def test_scan_one_fitting_spec_is_the_default(
    cli: Cli,
    four_port: Bench,
    world: World,
    specs: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (specs / "widget7.yaml").unlink()
    out = _scan_new_board(cli, world, monkeypatch, "\n\n")
    assert "Spec (number, name, or - for none) [1]: " in out
    assert _board("nrf54l15-1")[0] == "dk54"


def test_scan_one_fitting_spec_can_be_refused(
    cli: Cli, four_port: Bench, world: World, specs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (specs / "widget7.yaml").unlink()
    _scan_new_board(cli, world, monkeypatch, "-\n\n")
    assert _board("nrf54l15-1")[0] is None


def test_scan_typed_spec_is_checked(
    cli: Cli, four_port: Bench, world: World, specs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A typed name that isn't offered is checked as `board set --spec` checks it: refused and asked again if it's
    for another chip or not a valid name, taken with a warning if it can't be found."""
    out = _scan_new_board(cli, world, monkeypatch, "dk52\nhas space\nelsewhere\n\n")
    assert "spec dk52 is for a nRF52833_xxAA, not a nRF54L15" in out
    assert "invalid spec name 'has space'" in out
    assert f"Warning: no spec elsewhere in {specs}: can't check it" in out
    assert _board("nrf54l15-1")[0] == "elsewhere"


def test_scan_no_fitting_spec(
    cli: Cli, four_port: Bench, world: World, specs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("dk54", "widget7"):
        (specs / f"{name}.yaml").unlink()
    out = _scan_new_board(cli, world, monkeypatch, "anything\n\n")
    assert f"No spec in {specs} is for a nRF54L15." in out and "Spec (name, or empty for none): " in out
    assert _board("nrf54l15-1")[0] == "anything"


def test_scan_spec_dir_option(
    cli: Cli, four_port: Bench, world: World, specs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    _spec(other, "widget54", "nRF54L15")
    out = _scan_new_board(cli, world, monkeypatch, "\n\n", "--spec-dir", str(other))
    assert "widget54" in out and "dk54" not in out
    assert _board("nrf54l15-1")[0] == "widget54"
