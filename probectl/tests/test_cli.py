"""Tests for the `probectl` CLI: inventory edits, specs and tags, listings, `--json`, status, run, which, and scan with
its prompts."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import SERIAL, Cli, World
from probectl import Bench, Locks, rp2040
from probectl.cli import EXIT_BUSY

#: A command that prints the probectl variables it got, as JSON.
DUMP_ENV = [
    sys.executable,
    "-c",
    "import json, os; print(json.dumps({k: v for k, v in os.environ.items() if k.startswith('PROBE')}))",
]


def test_setup_through_the_cli(cli: Cli, world: World) -> None:
    world.probe(SERIAL, [0, 1, 2, 3])
    code, out, _ = cli("probe", "list")
    assert code == 0
    assert "is empty" in out and f"1209:0001:{SERIAL}  Fake CMSIS-DAP, 4 interfaces" in out
    assert cli("probe", "add", "swd4", "--selector", f"1209:0001:{SERIAL}", "--ports", "4", "--tag", "dut")[0] == 0
    assert cli("probe", "add", "hand", "--selector", "1366:0101:J1", "--manual")[0] == 0
    assert (
        cli("board", "add", "dk52-a", "--chip", "nRF52833_xxAA", "--at", "swd4.0", "--spec", "dk52", "--tag", "ci")[0]
        == 0
    )
    assert cli("board", "add", "spare", "--chip", "nRF54L15", "--dpidr", "0x6BA02477")[0] == 0
    assert cli("board", "add", "hb", "--chip", "nRF54L15", "--at", "hand")[0] == 0  # a one-port probe needs no .0
    code, out, _ = cli("probe", "list")
    lines = out.splitlines()
    assert lines[0] == "hand  1366:0101:J1  1 port, absent, manual"
    assert lines[1].split() == ["hand.0", "hb", "nRF54L15", "-"]
    assert lines[2] == f"swd4  1209:0001:{SERIAL}  4 ports, present  tags dut"
    assert lines[3].split() == ["swd4.0", "dk52-a", "nRF52833_xxAA", "dk52", "ci"]
    assert lines[4].split() == ["swd4.1", "-"]
    assert "1 unplaced board (--all lists them" in out
    code, out, _ = cli("probe", "list", "--all")
    assert "Unplaced boards:" in out and "spare" in out
    assert cli("board", "set", "spare", "--dpidr", "")[0] == 0
    assert Bench.open().inventory.board("spare").dpidr is None


def test_board_device_code_and_flash(cli: Cli, world: World) -> None:
    assert cli("board", "add", "g0", "--chip", "STM32G030C8Tx", "--device-code", "0x466", "--flash-kb", "64")[0] == 0
    board = Bench.open().inventory.board("g0")
    assert (board.device_code, board.flash_kb) == (0x466, 64)
    code, out, _ = cli("board", "show", "g0")
    assert code == 0
    assert re.search(r"Device code\s+0x466 \(STM32G03x/G04x\)", out)
    assert re.search(r"Flash\s+64 KB", out)
    data = json.loads(cli("board", "show", "g0", "--json")[1])
    assert (data["device_code"], data["flash_kb"]) == (0x466, 64)
    assert cli("board", "set", "g0", "--flash-kb", "128")[0] == 0
    board = Bench.open().inventory.board("g0")
    assert (board.device_code, board.flash_kb) == (0x466, 128)
    assert cli("board", "set", "g0", "--device-code", "", "--flash-kb", "")[0] == 0
    board = Bench.open().inventory.board("g0")
    assert (board.device_code, board.flash_kb) == (None, None)
    code, out, _ = cli("board", "show", "g0")
    assert re.search(r"Device code\s+-", out) and re.search(r"Flash\s+-", out)


def test_cli_errors(cli: Cli, four_port: Bench) -> None:
    code, _, err = cli("place", "dk52-a", "swd4")
    assert code == 1 and "has 4 ports: name one, as swd4.0" in err
    code, _, err = cli("board", "add", "x", "--chip", "nRF52833_xxAA", "--tag", "bad tag")
    assert code == 1 and "invalid tag 'bad tag'" in err
    code, _, err = cli("probe", "rm", "nope")
    assert code == 1 and "no probe nope" in err


def test_status(cli: Cli, four_port: Bench) -> None:
    assert cli("status")[1] == "No leases held.\n"
    other = Locks()
    holder = {"pid": 5, "host": "h", "purpose": "probectl shell", "repo": "/src/acme"}
    other.acquire(["port/swd4.1"], holder)
    code, out, _ = cli("status")
    lines = out.splitlines()
    assert code == 0 and lines[0].split() == ["Lease", "Holder"]
    assert lines[1].split(None, 1) == ["port/swd4.1", "pid 5 on h, purpose probectl shell, repo /src/acme"]
    assert json.loads(cli("status", "--json")[1]) == [{"lock": "port/swd4.1", "holder": holder}]
    assert "held by pid 5 (acme)" in cli("probe", "list")[1]
    other.release()
    other.acquire(["port/swd4.1"], {"pid": 6, "project": "widget"})  # an older client's holder
    assert "held by pid 6 (widget)" in cli("probe", "list")[1]
    assert "pid 6, project widget" in cli("status")[1]
    other.release()


def test_cli_holder_records_repo_and_worktree(cli: Cli, four_port: Bench, tmp_path: Path) -> None:
    """A lease the CLI takes records the repo (shared by its worktrees) and the worktree, and no project."""
    repo = tmp_path / "widget"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
        check=True,
    )
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(tmp_path / "wt")], check=True)
    os.chdir(tmp_path / "wt")
    script = "import json\nfrom probectl import Locks\nprint(json.dumps(Locks().holder_of('port/swd4.0')))"
    code, out, _ = cli("run", "--board", "dk52-a", "--", sys.executable, "-c", script)
    holder = json.loads(out.strip().splitlines()[-1])
    assert code == 0
    assert holder["repo"] == str(repo.resolve()) and holder["worktree"] == str((tmp_path / "wt").resolve())
    assert "project" not in holder and holder["purpose"].startswith("probectl run: ")


def test_run_by_spec(cli: Cli, four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROBE_RS_PROBE", "stale")
    code, out, _ = cli("run", "--spec", "nrf54l15dk", "--", *DUMP_ENV)
    assert code == 0
    env = json.loads(out.strip().splitlines()[-1])
    env = {k: v for k, v in env.items() if k not in ("PROBECTL_PROBE_RS", "PROBECTL_DB", "PROBECTL_STATE_DIR")}
    assert env == {
        "PROBECTL_PROBE": "swd4",
        "PROBE_RS_PROBE": f"1209:0001-1:{SERIAL}",
        "PROBECTL_PORT": "swd4.1",
        "PROBECTL_BOARD": "dk54-a",
        "PROBECTL_CHIP": "nRF54L15",
    }
    assert four_port.status() == []


def test_run_passes_exit_code_and_holds_lease(cli: Cli, four_port: Bench, tmp_path: Path) -> None:
    script = "from probectl import Locks, Busy\ntry:\n    Locks().acquire(['port/swd4.0'], {})\nexcept Busy:\n    raise SystemExit(3)\n"
    code, _, _ = cli("run", "--board", "dk52-a", "--", sys.executable, "-c", script)
    assert code == 3  # the child saw the port held, and its status came through


def test_run_busy(cli: Cli, four_port: Bench) -> None:
    other = Locks()
    other.acquire(["port/swd4.0"], {"pid": 5, "repo": "/src/esp32-swd"})
    code, _, err = cli("run", "--probe", "swd4.0", "--", "true")
    assert code == EXIT_BUSY
    assert "port/swd4.0 is in use by pid 5, repo /src/esp32-swd. Pass --wait to wait" in err
    other.release()


def test_targets_by_spec_and_tags(cli: Cli, four_port: Bench, world: World) -> None:
    """`--spec` and `--tag` pick a board with that spec and every tag; they combine, and `--tag` repeats."""
    world.target(f"1209:0001-2:{SERIAL}", "nRF54L", [0x54B, 0x1])
    four_port.add_board("dk54-b", "nRF54L15", at=("swd4", 2), spec="nrf54l15dk", tags={"ci", "erase"})
    assert cli("which", "--spec", "nrf54l15dk")[1].strip() == f"1209:0001-1:{SERIAL}"
    assert cli("which", "--tag", "erase")[1].strip() == f"1209:0001-2:{SERIAL}"
    assert cli("which", "--spec", "nrf54l15dk", "--tag", "ci", "--tag", "erase")[1].strip() == f"1209:0001-2:{SERIAL}"
    data = json.loads(cli("which", "--spec", "nrf52833dk", "--json")[1])
    assert data["board"] == "dk52-a"
    code, _, err = cli("which", "--spec", "nrf52833dk", "--tag", "ci")
    assert code == 1 and "no nrf52833dk board tagged ci" in err
    code, out, _ = cli("run", "--tag", "ci", "--tag", "erase", "--", *DUMP_ENV)
    assert code == 0 and json.loads(out.strip().splitlines()[-1])["PROBECTL_BOARD"] == "dk54-b"


def test_which(cli: Cli, four_port: Bench) -> None:
    assert cli("which", "--board", "dk54-a")[1].strip() == f"1209:0001-1:{SERIAL}"
    assert cli("which", "--probe", "swd4")[1].strip() == f"1209:0001:{SERIAL}"
    assert cli("which", "--probe", "swd4.3")[1].strip() == f"1209:0001-3:{SERIAL}"
    assert four_port.status() == []


def test_scan_output_and_status(cli: Cli, four_port: Bench, world: World) -> None:
    code, out, _ = cli("scan", "--dry-run")
    assert code == 0 and out.strip().endswith("Nothing to do.")
    world.target(f"1209:0001-2:{SERIAL}", "nRF54L", [0x999, 0x1])
    code, out, _ = cli("scan", "--dry-run")
    assert code == 1 and "unknown board: nRF54L15, device ID 0000099900000001" in out
    code, out, _ = cli("scan", "--no-input")
    assert code == 1 and "need attention" in out


def test_scan_interactive_new_board(cli: Cli, four_port: Bench, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.target(f"1209:0001-2:{SERIAL}", "nRF54L", [0x999, 0x1])
    answers = "n\n\n\nspare board\nbad,tag\nci erase\n"
    code, out, _ = cli("scan", "-i", stdin=answers, monkeypatch=monkeypatch)
    assert code == 0, out
    assert "Spec" not in out and "invalid tag 'bad,tag'" in out
    assert "warning: specs weren't offered for nrf54l15-1: BOARDSPEC_DIR isn't set" in out
    board = Bench.open().inventory.board("nrf54l15-1")
    assert board.chip == "nRF54L15" and board.description == "spare board"
    assert board.spec is None and board.tags == {"ci", "erase"}
    assert board.placement is not None and board.placement.port_name == "swd4.2"
    assert cli("scan", "--dry-run")[0] == 0


def test_scan_interactive_existing_board_and_probe(
    cli: Cli, four_port: Bench, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    four_port.inventory.add_board("old", "nRF52833_xxAA", spec="nrf52833dk")
    world.probe("NEW1", None)
    world.target("1209:0001:NEW1", "nRF52", [0x123, 0x1], chip="nRF52840_xxAA")
    answers = "hand\ny\ne\n1\n"
    code, out, _ = cli("scan", "-i", stdin=answers, monkeypatch=monkeypatch)
    assert code == 0, out
    inv = Bench.open().inventory
    assert inv.probe("hand").manual and inv.probe("hand").ports == 1
    old = inv.board("old")
    assert old.device_id == "0000012300000001" and old.placement is not None and old.placement.port_name == "hand.0"


def test_scan_eof_skips(cli: Cli, four_port: Bench, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.target(f"1209:0001-2:{SERIAL}", "nRF54L", [0x999, 0x1])
    code, out, _ = cli("scan", "-i", stdin="", monkeypatch=monkeypatch)
    assert code == 0 and "skipped" in out


def test_missing_probe_rs(cli: Cli, four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without probe-rs, list says presence is unknown and why, and scan fails rather than reporting probes gone."""
    monkeypatch.setenv("PROBECTL_PROBE_RS", "/nonexistent/probe-rs")
    code, out, err = cli("probe", "list")
    assert code == 0
    assert out.splitlines()[0] == f"swd4  1209:0001:{SERIAL}  4 ports, unknown  tags dut"
    assert "can't tell which probes are on USB: probe-rs not found (/nonexistent/probe-rs)" in err
    code, out, err = cli("scan", "--no-input")
    assert code == 1 and "can't scan: probe-rs not found" in err and "not on USB" not in out
    code, _, err = cli("which", "--spec", "nrf54l15dk")
    assert code == 1 and "can't find any nrf54l15dk board: probe-rs not found" in err


def test_missing_probe_rs_with_empty_inventory(cli: Cli, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROBECTL_PROBE_RS", "/nonexistent/probe-rs")
    code, out, err = cli("probe", "list")
    assert code == 0 and "is empty" in out and "probe-rs not found" in err


def test_list_is_under_probe(cli: Cli, four_port: Bench) -> None:
    code, _, err = cli("list")
    assert code == 2 and "No such command 'list'" in err


def test_board_list_and_show(cli: Cli, four_port: Bench) -> None:
    four_port.inventory.add_board("spare", "nRF54L15", dpidr=0x6BA02477, description="in the drawer")
    code, out, _ = cli("board", "list")
    lines = out.splitlines()
    assert code == 0 and lines[0].split() == ["Board", "Chip", "Port", "Spec", "Tags", "Description"]
    assert lines[1].split() == ["dk52-a", "nRF52833_xxAA", "swd4.0", "nrf52833dk"]
    assert lines[2].split() == ["dk54-a", "nRF54L15", "swd4.1", "nrf54l15dk", "ci"]
    assert lines[3].split() == ["spare", "nRF54L15", "-", "-", "in", "the", "drawer"]
    code, out, _ = cli("board", "show", "dk52-a")
    assert code == 0 and out.splitlines()[0] == "dk52-a"
    fields = dict(re.split(r"\s{2,}", line.strip(), maxsplit=1) for line in out.splitlines()[1:])
    assert fields["Chip"] == "nRF52833_xxAA" and fields["Device ID"] == "0000052a00000001"
    assert fields["Port"] == "swd4.0 (probe present)" and fields["Lease"] == "free"
    assert fields["Spec"] == "nrf52833dk" and fields["Tags"] == "-"
    out = cli("board", "show", "spare")[1]
    assert "0x6BA02477" in out and "unplaced" in out
    other = Locks()
    other.acquire(["port/swd4.0"], {"pid": 5, "repo": "/src/acme"})
    assert "held by pid 5, repo /src/acme" in cli("board", "show", "dk52-a")[1]
    data = json.loads(cli("board", "show", "dk52-a", "--json")[1])
    assert data["placement"]["held"] and data["placement"]["holder"] == {"pid": 5, "repo": "/src/acme"}
    assert (data["spec"], data["tags"]) == ("nrf52833dk", [])
    other.release()
    code, _, err = cli("board", "show", "nope")
    assert code == 1 and "no board nope" in err


def test_probe_show(cli: Cli, four_port: Bench) -> None:
    code, out, _ = cli("probe", "show", "swd4")
    lines = out.splitlines()
    assert code == 0 and lines[0] == "swd4"
    assert lines[3].split() == ["On", "USB", "present"]
    assert lines[4].split() == ["Interfaces", *(f"1209:0001-{n}:{SERIAL}," for n in range(3)), f"1209:0001-3:{SERIAL}"]
    assert ["Tags", "dut"] in [line.split() for line in lines]
    assert ["swd4.1", "dk54-a", "nRF54L15", "nrf54l15dk", "ci"] in [line.split() for line in lines]
    data = json.loads(cli("probe", "show", "swd4", "--json")[1])
    assert data["present"] is True and data["ports"] == 4 and data["tags"] == ["dut"]
    assert data["port_status"][2] == {"port": "swd4.2", "board": None, "held": False, "holder": None}
    assert len(data["interfaces"]) == 4


def test_json_listings(cli: Cli, four_port: Bench, world: World) -> None:
    world.probe("NEW1", None)
    four_port.inventory.add_board("spare", "nRF54L15")
    data = json.loads(cli("probe", "list", "--json")[1])
    assert [p["name"] for p in data["probes"]] == ["swd4"]
    assert data["probes"][0]["port_status"][0]["board"] == "dk52-a"
    assert data["unknown"] == [{"selector": "1209:0001:NEW1", "name": "Fake CMSIS-DAP", "interfaces": 1}]
    assert [b["name"] for b in data["unplaced"]] == ["spare"] and data["probe_rs_error"] is None
    boards = json.loads(cli("board", "list", "--json")[1])
    assert [b["name"] for b in boards] == ["dk52-a", "dk54-a", "spare"]
    assert boards[0]["placement"]["port_name"] == "swd4.0" and boards[2]["placement"] is None
    assert json.loads(cli("which", "--board", "dk54-a", "--json")[1]) == {
        "selector": f"1209:0001-1:{SERIAL}",
        "probe": "swd4",
        "port": "swd4.1",
        "board": "dk54-a",
    }
    assert json.loads(cli("which", "--probe", "swd4", "--json")[1])["port"] is None


def test_json_edits(cli: Cli, world: World) -> None:
    world.probe(SERIAL, [0, 1])
    probe = json.loads(cli("probe", "add", "swd2", "--selector", f"1209:0001:{SERIAL}", "--ports", "2", "--json")[1])
    assert probe == {
        "name": "swd2",
        "selector": f"1209:0001:{SERIAL}",
        "ports": 2,
        "manual": False,
        "description": "",
        "tags": [],
    }
    assert json.loads(cli("probe", "set", "swd2", "--manual", "--json")[1])["manual"] is True
    board = json.loads(cli("board", "add", "b1", "--chip", "nRF52833_xxAA", "--at", "swd2.1", "--json")[1])
    assert board["placement"]["port_name"] == "swd2.1" and board["chip"] == "nRF52833_xxAA"
    assert json.loads(cli("board", "set", "b1", "--dpidr", "0x10", "--json")[1])["dpidr"] == 16
    assert json.loads(cli("board", "add", "b2", "--chip", "nRF54L15", "--json")[1])["placement"] is None
    placed = json.loads(cli("place", "b2", "swd2.1", "--json")[1])
    assert placed["board"]["placement"]["port_name"] == "swd2.1" and placed["displaced"] == "b1"
    assert json.loads(cli("unplace", "b2", "--json")[1])["placement"] is None
    assert json.loads(cli("board", "rename", "b2", "b3", "--json")[1])["name"] == "b3"
    assert json.loads(cli("board", "rm", "b3", "--json")[1]) == {"removed": "b3"}
    assert json.loads(cli("probe", "rm", "swd2", "--json")[1]) == {"removed": "swd2"}


def test_board_rename(cli: Cli, four_port: Bench) -> None:
    code, out, _ = cli("board", "rename", "dk52-a", "dk40-a")
    assert code == 0 and out == "Renamed board dk52-a to dk40-a.\n"
    assert cli("which", "--spec", "nrf52833dk")[1].strip() == f"1209:0001-0:{SERIAL}"
    other = Locks()
    other.acquire(["port/swd4.0"], {"pid": 5})
    code, _, err = cli("board", "rename", "dk40-a", "dk40-b")
    assert code == EXIT_BUSY and "port/swd4.0 is in use by pid 5" in err
    other.release()


def test_scan_reports_resized_probe(cli: Cli, four_port: Bench, world: World) -> None:
    """Scan's text and JSON name a probe whose port count grew, and a dry run that would grow one exits 1."""
    four_port.inventory.set_probe("swd4", ports=2)
    code, out, _ = cli("scan", "--dry-run")
    assert code == 1 and "Probe swd4: would have 4 ports (was 2)." in out and "Nothing to do." not in out
    code, out, _ = cli("scan", "--json", "--dry-run")
    assert code == 1 and json.loads(out)["resized"] == [{"name": "swd4", "ports": 4, "was": 2}]
    code, out, _ = cli("scan", "--no-input")
    assert code == 0 and "Probe swd4: 4 ports (was 2)." in out
    assert json.loads(cli("scan", "--json")[1])["resized"] == []


def test_scan_json(cli: Cli, four_port: Bench, world: World) -> None:
    world.target(f"1209:0001-2:{SERIAL}", "nRF54L", [0x999, 0x1])
    code, out, _ = cli("scan", "--json")
    data = json.loads(out)
    assert code == 1 and data["needs_attention"] == ["swd4.2"] and not data["dry_run"]
    by_port = {r["port"]: r for r in data["ports"]}
    assert by_port["swd4.0"]["outcome"] == "verified" and by_port["swd4.0"]["board"] == "dk52-a"
    assert by_port["swd4.0"]["spec"] == "nrf52833dk" and by_port["swd4.2"]["spec"] is None
    assert by_port["swd4.2"]["outcome"] == "identify"
    code, _, err = cli("scan", "--json", "-i")
    assert code == 2 and "--json can't ask questions" in err


def test_scan_json_says_which_boards_were_rebooted(
    cli: Cli, four_port: Bench, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run reads an RP2040's flash ID too, rebooting it, and says so; other ports say they weren't."""
    monkeypatch.setattr(rp2040, "REBOOT_SETTLE", 0)
    world.target(f"1209:0001-2:{SERIAL}", "RP2040", [0x50031519, 0x08968F1C], designer="Raspberry Pi Trading Ltd")
    code, out, _ = cli("scan", "--json", "--dry-run", "swd4.0", "swd4.2")
    by_port = {r["port"]: r for r in json.loads(out)["ports"]}
    assert code == 1  # the RP2040 would be identified
    assert by_port["swd4.2"]["rebooted"] is True and by_port["swd4.0"]["rebooted"] is False
    assert by_port["swd4.2"]["message"].endswith("; rebooted to read its flash ID")
    code, out, _ = cli("scan", "--dry-run", "swd4.2")
    assert code == 1 and "device ID 5003151908968f1c; could be RP2040; rebooted to read its flash ID" in out


def test_target_options(cli: Cli, four_port: Bench) -> None:
    code, _, err = cli("which", "--board", "dk52-a", "--probe", "swd4")
    assert code == 2 and "give --spec and --tag (either or both), or --board, or --probe" in err
    code, _, err = cli("which")
    assert code == 2 and "give --spec and --tag" in err
    code, _, err = cli("run", "--board", "dk52-a")
    assert code == 2 and "nothing to run" in err
    code, out, _ = cli("run", "--board", "dk52-a", sys.executable, "-c", "print('no dashes')")
    assert code == 0 and out.strip() == "no dashes"


def test_scan_interactive_stm32g0_candidates(
    cli: Cli, four_port: Bench, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new STM32G0: the chip is asked first, from numbered candidates, and the name follows from the line."""
    four_port.add_board("stm32g031-1", "STM32G031K8", device_id="aa")
    world.stm32g0(f"1209:0001-3:{SERIAL}", [0x00360070, 0x4E325006, 0x20373830])
    code, out, _ = cli("scan", "-i", "swd4.3", stdin="n\n2\n\n\n\n", monkeypatch=monkeypatch)
    assert code == 0, out
    assert (
        "swd4.3: unknown board (STMicroelectronics STM32G03x/G04x, Cortex-M0+, 64 KB flash, 48 pins, "
        "device ID 003600704e32500620373830)" in out
    )
    assert "1) STM32G030C8" in out and "3) STM32G041C8" in out
    assert "Chip (number or probe-rs name) [1]:" in out and "Name [stm32g031-2]:" in out
    board = Bench.open().inventory.board("stm32g031-2")
    assert board.chip == "STM32G031C8" and board.device_id == "003600704e32500620373830"
    assert (board.dpidr, board.device_code, board.flash_kb) == (0x0BC11477, 0x466, 64)


def test_scan_json_locked(cli: Cli, four_port: Bench, world: World) -> None:
    world.target(f"1209:0001-1:{SERIAL}", "nRF54L", None)
    code, out, _ = cli("scan", "--json", "swd4.0", "swd4.1")
    assert code == 0
    by_port = {r["port"]: r for r in json.loads(out)["ports"]}
    assert by_port["swd4.0"]["locked"] is None
    locked = "debug port locked (APPROTECT); erase-all to unlock"
    assert by_port["swd4.1"]["outcome"] == "unverified" and by_port["swd4.1"]["locked"] == locked
    assert locked in by_port["swd4.1"]["message"]


def test_scan_json_locked_unknown(cli: Cli, four_port: Bench, world: World) -> None:
    """A locked chip with nothing recorded on its port is reported locked, needs attention, and keeps what was read."""
    world.target(f"1209:0001-2:{SERIAL}", "nRF54L", None)
    code, out, _ = cli("scan", "--json", "swd4.2")
    data = json.loads(out)
    assert code == 1 and data["needs_attention"] == ["swd4.2"]
    (port,) = data["ports"]
    assert port["outcome"] == "locked" and port["locked"] == "debug port locked (APPROTECT); erase-all to unlock"
    assert port["read"]["device_code"] == 0x01C and port["chip"] == "nRF54L15"


def test_scan_interactive_doesnt_ask_about_a_locked_chip(
    cli: Cli, four_port: Bench, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`scan -i` asks nothing about a locked chip, and says how to deal with it."""
    world.target(f"1209:0001-2:{SERIAL}", "nRF54L", None)
    code, out, _ = cli("scan", "-i", "swd4.2", stdin="", monkeypatch=monkeypatch)
    assert code == 1, out
    assert "[n]ew board" not in out and "need attention" not in out
    assert "1 port(s) have a locked chip: erase-all to unlock it and scan again" in out
    assert Bench.open().inventory.board_at("swd4", 2) is None


def test_scan_json_identify_fields(cli: Cli, four_port: Bench, world: World) -> None:
    world.stm32g0(f"1209:0001-3:{SERIAL}", [0x1, 0x2, 0x3])
    code, out, _ = cli("scan", "--json", "--dry-run", "swd4.3")
    assert code == 1
    (port,) = json.loads(out)["ports"]
    assert port["outcome"] == "identify"
    assert port["read"] == {
        "dpidr": 0x0BC11477,
        "vendor": "STMicroelectronics",
        "device_code": 0x466,
        "family": "STM32G0",
        "line": "STM32G03x/G04x",
        "lines": ["STM32G030", "STM32G031", "STM32G041"],
        "flash_kb": 64,
        "package": 7,
        "pins": "C",
        "core": "Cortex-M0+",
        "chip": None,
        "device_id": "000000010000000200000003",
    }
    assert port["chip"] is None
    assert port["candidates"] == ["STM32G030C8", "STM32G031C8", "STM32G041C8"]
    assert port["suggested_name"] == "stm32g030-1"
    code, out, _ = cli("scan", "--dry-run", "swd4.3")
    assert "could be STM32G030C8, STM32G031C8, STM32G041C8" in out
    verified = {r["port"]: r for r in json.loads(cli("scan", "--json", "--dry-run")[1])["ports"]}["swd4.0"]
    assert "read" not in verified


def test_scan_recorded_chip_isnt_shown_as_read(cli: Cli, four_port: Bench, world: World) -> None:
    """A board recorded without a device ID: its chip is the default, but the text and `read` show what was read."""
    four_port.add_board("stm32g030-1", "STM32G030C8", at=("swd4", 3))
    world.stm32g0(f"1209:0001-3:{SERIAL}", [0x00360070, 0x4E325006, 0x20373830])
    code, out, _ = cli("scan", "--dry-run", "swd4.3")
    assert code == 1
    assert (
        "unknown board: STMicroelectronics STM32G03x/G04x, Cortex-M0+, 64 KB flash, 48 pins, "
        "device ID 003600704e32500620373830; could be STM32G030C8, STM32G031C8, STM32G041C8; "
        "stm32g030-1 is recorded here" in " ".join(out.split())
    )
    (port,) = json.loads(cli("scan", "--json", "--dry-run", "swd4.3")[1])["ports"]
    assert port["read"]["chip"] is None and port["read"]["line"] == "STM32G03x/G04x"
    assert port["chip"] == "STM32G030C8"


def test_scan_errors_and_status(cli: Cli, four_port: Bench, world: World) -> None:
    """A port scan can't read is an error, in the text and the JSON, and fails the scan."""
    world.set_probe(SERIAL, inaccessible=True)
    code, out, _ = cli("scan", "--no-input", "--clear-empty", "swd4.0")
    assert code == 1
    assert re.search(r"swd4\.0\s+error\s+no permission to open the probe", out)
    assert "1 port(s) couldn't be read: the boards recorded there stay." in out
    code, out, _ = cli("scan", "--json", "swd4.0")
    assert code == 1 and json.loads(out)["errors"] == ["swd4.0"]
    assert Bench.open().inventory.board("dk52-a").placement is not None


def test_scan_interactive_asks_again_for_a_taken_name(
    cli: Cli, four_port: Bench, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.probe("NEW1", None)
    world.target("1209:0001:NEW1", "nRF54L", [0x999, 0x1])
    answers = "swd4\nbad name\nhand\n\nn\n\ndk54-a\nnew54\n\n\n"
    code, out, _ = cli("scan", "-i", stdin=answers, monkeypatch=monkeypatch)
    assert code == 0, out
    assert "There's already a probe swd4." in out and "invalid probe name 'bad name'" in out
    assert "There's already a board dk54-a." in out
    inv = Bench.open().inventory
    assert inv.probe("hand").ports == 1
    assert inv.board("new54").placement.port_name == "hand.0"  # type: ignore[union-attr]


def test_unusable_lock_dir_is_an_error(
    cli: Cli, four_port: Bench, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    state = tmp_path / "locked-state"
    state.mkdir(mode=0o500)
    monkeypatch.setenv("PROBECTL_STATE_DIR", str(state))
    code, out, err = cli("scan", "--no-input")
    assert code == 1
    assert "Permission denied" in err and str(state) in err and "Traceback" not in err + out


def test_broken_inventory_is_an_error(cli: Cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "broken.db"
    db.write_text("not a database, just text that's long enough to have a header" * 4)
    monkeypatch.setenv("PROBECTL_DB", str(db))
    code, out, err = cli("board", "list")
    assert code == 1
    assert err.strip() == f"probectl: inventory {db}: file is not a database"
    assert "Traceback" not in err + out
