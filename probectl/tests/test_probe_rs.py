"""Tests for `probe_rs`: parsing what probe-rs 0.32 prints for `list` and `read`, and telling a port where nothing
answers from a probe-rs failure."""

from __future__ import annotations

import re
import subprocess

import pytest

from conftest import World
from probectl import ProbeRs
from probectl.probe_rs import ProbeRsError

SEL = "1366:0101:J1"


def answering(monkeypatch: pytest.MonkeyPatch, stdout: str, returncode: int = 0) -> ProbeRs:
    """A `ProbeRs` whose every command prints `stdout`."""
    probe_rs = ProbeRs()
    monkeypatch.setattr(probe_rs, "_run", lambda *args: subprocess.CompletedProcess(list(args), returncode, stdout, ""))
    return probe_rs


def test_list_marks_inaccessible_probes(world: World) -> None:
    world.probe("J1", None, vid="1366", pid="0101", kind="J-Link")
    world.probe("SER4", [0, 1])
    world.set_probe("SER4", inaccessible=True)
    listed = ProbeRs().list_probes()
    assert [(str(p.selector), p.kind, p.inaccessible) for p in listed] == [
        ("1366:0101:J1", "J-Link", False),
        ("1209:0001-0:SER4", "CMSIS-DAP", True),
        ("1209:0001-1:SER4", "CMSIS-DAP", True),
    ]


@pytest.mark.parametrize(
    "stdout",
    [
        "10000060: 0000052a 00000001\n",  # hex-table, 0.32's default
        "0000052a 00000001\n",  # simple-hex, as 0.32's `read --help` describes the default
    ],
)
def test_read_words_takes_either_format(monkeypatch: pytest.MonkeyPatch, stdout: str) -> None:
    assert answering(monkeypatch, stdout).read_words(SEL, "nRF52833_xxAA", 0x10000060, 2) == [0x52A, 0x1]


def test_read_words_across_hex_table_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    words = list(range(10))
    stdout = (
        "20000000: "
        + " ".join(f"{w:08x}" for w in words[:8])
        + "\n20000020: "
        + " ".join(f"{w:08x}" for w in words[8:])
    )
    assert answering(monkeypatch, stdout).read_words(SEL, "nRF52833_xxAA", 0x20000000, 10) == words


@pytest.mark.parametrize("stdout", ["", "Error: something\n", "10000060: 0000052a\n"])
def test_read_words_fails_without_all_the_words(monkeypatch: pytest.MonkeyPatch, stdout: str) -> None:
    with pytest.raises(ProbeRsError):
        answering(monkeypatch, stdout).read_words(SEL, "nRF52833_xxAA", 0x10000060, 2)


def test_read_through_the_fake(world: World) -> None:
    world.probe("J1", None, vid="1366", pid="0101", kind="J-Link")
    world.target(SEL, "nRF52", [0x52A, 0x1], chip="nRF52833_xxAA")
    assert ProbeRs().read_device_id(SEL, "nRF52833_xxAA") == "0000052a00000001"


def test_attach(world: World) -> None:
    world.probe("J1", None, vid="1366", pid="0101", kind="J-Link")
    probe_rs = ProbeRs()
    attach = probe_rs.attach(SEL)
    assert not attach.answered and attach.message == "nothing answers"
    world.target(SEL, "nRF52", [0x52A, 0x1], chip="nRF52833_xxAA")
    assert probe_rs.attach(SEL).chip == "nRF52833_xxAA"
    world.target(SEL, "nRF52", [0x52A, 0x1])
    attach = probe_rs.attach(SEL)
    assert attach.answered and attach.chip is None and attach.designers == ("Nordic VLSI ASA",)


@pytest.mark.parametrize(
    ("state", "message"),
    [
        ({"inaccessible": True}, "no permission to open the probe: this user needs read-write access"),
        ({"busy": True}, "the probe is busy: another program has it open (probe-rs: interface is busy)"),
    ],
)
def test_attach_failures_are_errors(world: World, state: dict[str, bool], message: str) -> None:
    world.probe("J1", None, vid="1366", pid="0101", kind="J-Link")
    world.set_probe("J1", **state)
    with pytest.raises(ProbeRsError, match="^" + re.escape(message)):
        ProbeRs().attach(SEL)


def test_unrecognized_info_output_is_an_error(world: World) -> None:
    world.probe("J1", None, vid="1366", pid="0101", kind="J-Link")
    world.target(SEL, "nRF52", [0x52A, 0x1], info_error="Error: Something new went wrong.")
    with pytest.raises(ProbeRsError, match=re.escape("unrecognized output: Error: Something new went wrong.")):
        ProbeRs().attach(SEL)


def test_timeout(world: World) -> None:
    world.probe("J1", None, vid="1366", pid="0101", kind="J-Link")
    world.target(SEL, "nRF52", [0x52A, 0x1], hang=True)
    with pytest.raises(ProbeRsError, match=re.escape("probe-rs info timed out after 0.5s")):
        ProbeRs(timeout=0.5).attach(SEL)
