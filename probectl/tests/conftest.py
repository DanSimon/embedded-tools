"""Shared fixtures for probectl's tests: an isolated inventory and lock dir, and a fake probe-rs and CMSIS-DAP link
with a fake bench."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import probectl.dap
from fake_dap import opener
from probectl import Bench
from probectl.cli import main

HERE = Path(__file__).parent


class World:
    """What the fake probe-rs sees: probes on USB and the targets on their ports. Changes are written at once."""

    def __init__(self, path: Path, log: Path) -> None:
        self.path = path
        self.log = log
        self.probes: list[dict[str, Any]] = []
        self.targets: dict[str, dict[str, Any]] = {}
        self.save()

    def save(self) -> None:
        self.path.write_text(json.dumps({"probes": self.probes, "targets": self.targets}))

    def probe(
        self,
        serial: str,
        interfaces: list[int] | None = None,
        vid: str = "1209",
        pid: str = "0001",
        kind: str = "CMSIS-DAP",
    ) -> None:
        """Plug in a probe; `interfaces` None means one interface with no number."""
        self.probes.append(
            {"name": f"Fake {kind}", "vid": vid, "pid": pid, "serial": serial, "interfaces": interfaces, "kind": kind}
        )
        self.save()

    def set_probe(self, serial: str, **state: Any) -> None:
        """Change a plugged-in probe: `inaccessible=True` (no permission to open it), `busy=True` (another program
        has it open)."""
        for p in self.probes:
            if p["serial"] == serial:
                p.update(state)
        self.save()

    def unplug(self, serial: str) -> None:
        self.probes = [p for p in self.probes if p["serial"] != serial]
        self.save()

    def target(
        self,
        selector: str,
        family: str,
        device_id: list[int] | None,
        *,
        chip: str | None = None,
        designer: str = "Nordic VLSI ASA",
        **model: Any,
    ) -> None:
        """Put a target on the port at `selector`. `chip` is what probe-rs autodetects (None: it can't), and
        `designer` the vendor its verbose info names. `model` sets what `fake_dap` reads (`dpidr`, `device_code`,
        `flash_kb`, `package`)."""
        self.targets[selector] = {"chip": chip, "family": family, "device_id": device_id, "designer": designer, **model}
        self.save()

    def stm32g0(self, selector: str, uid: list[int] | None, **model: Any) -> None:
        """Put an STM32G030C8 (as measured: device code 0x466, 64 KB, package 7) on the port at `selector`."""
        self.target(selector, "STM32G0", uid, designer="STMicroelectronics", **model)

    def remove(self, selector: str) -> None:
        self.targets.pop(selector, None)
        self.save()

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture(autouse=True)
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    """An empty fake bench, an empty inventory and lock dir, and no project from the environment."""
    fake = tmp_path / "bin" / "probe-rs"
    fake.parent.mkdir()
    fake.write_text(
        f"#!{sys.executable}\nimport runpy; runpy.run_path({str(HERE / 'fake_probe_rs.py')!r}, run_name='__main__')\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PROBECTL_PROBE_RS", str(fake))
    monkeypatch.setenv("FAKE_PROBE_RS_WORLD", str(tmp_path / "world.json"))
    monkeypatch.setenv("FAKE_PROBE_RS_LOG", str(tmp_path / "probe-rs.log"))
    monkeypatch.setenv("PROBECTL_DB", str(tmp_path / "data" / "bench.db"))
    monkeypatch.setenv("PROBECTL_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("PROBECTL_PROJECT", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(probectl.dap, "open_usb", opener(str(tmp_path / "world.json"), str(tmp_path / "probe-rs.log")))
    return World(tmp_path / "world.json", tmp_path / "probe-rs.log")


@pytest.fixture
def bench() -> Iterator[Bench]:
    """The test's inventory, opened."""
    b = Bench.open()
    yield b
    b.close()


#: The serial of the four-port bench probe the `four_port` fixture sets up.
SERIAL = "SER4"


@pytest.fixture
def four_port(world: World, bench: Bench) -> Bench:
    """A four-port probe `swd4` (labelled esp32-swd=dut) with an nRF52 on port 0 and an nRF54L on port 1.

    The inventory knows both boards by device ID: `dk52-a` (acme=nrf52833) and `dk54-a` (acme=nrf54l15).
    """
    world.probe(SERIAL, [0, 1, 2, 3])
    world.target(f"1209:0001-0:{SERIAL}", "nRF52", [0x52A, 0x1], chip="nRF52833_xxAA")
    world.target(f"1209:0001-1:{SERIAL}", "nRF54L", [0x54A, 0x1])
    bench.inventory.add_probe("swd4", f"1209:0001:{SERIAL}", ports=4, profiles={"esp32-swd": "dut"})
    bench.add_board(
        "dk52-a", "nRF52833_xxAA", at=("swd4", 0), device_id="0000052a00000001", profiles={"acme": "nrf52833"}
    )
    bench.add_board("dk54-a", "nRF54L15", at=("swd4", 1), device_id="0000054a00000001", profiles={"acme": "nrf54l15"})
    return bench


class Cli:
    """Runs `probectl` in-process, returning its exit status and output."""

    def __init__(self, capsys: pytest.CaptureFixture[str]) -> None:
        self.capsys = capsys

    def __call__(
        self, *argv: str, stdin: str | None = None, monkeypatch: pytest.MonkeyPatch | None = None
    ) -> tuple[int, str, str]:
        self.capsys.readouterr()
        if stdin is not None:
            import io

            assert monkeypatch is not None
            monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = main(list(argv))
        out, err = self.capsys.readouterr()
        return code, out, err


@pytest.fixture
def cli(capfd: pytest.CaptureFixture[str]) -> Cli:
    """Run `probectl` in-process. Its output includes what commands it runs print."""
    return Cli(capfd)
