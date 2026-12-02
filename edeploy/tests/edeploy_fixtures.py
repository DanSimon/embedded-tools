"""Shared fixtures for edeploy's tests: a clean environment with probectl's state in a temporary directory, a project
with specs (and a way to add settings to it), a fake `cargo` on PATH, a fake post-build command, and a fake bench
(probectl's fake `probe-rs` and a temporary inventory).

Test modules star-import this rather than it being a `conftest.py`: probectl's tests import their own conftest by the
bare name `conftest`, which a second top-level conftest in the session would replace."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from probectl import Bench, Board

HERE = Path(__file__).parent
#: The fake probe-rs probectl's own tests use, driven by a JSON world file.
FAKE_PROBE_RS = HERE.parents[1] / "probectl" / "tests" / "fake_probe_rs.py"

__all__ = ["bench", "cargo", "clean_env", "post_build", "project"]

NRF52833 = """\
chip:
  model: nrf52833
rust:
  target: thumbv7em-none-eabihf
  features: nrf52833
probe:
  chip: nRF52833_xxAA
"""


#: Variables of the machine, or of a lease the test run is under, that a test mustn't see.
LEAKS = (
    "BOARDSPEC_DIR",
    "BOARDSPEC_BOARD",
    "PROBECTL_PROJECT",
    "PROBECTL_PORT",
    "PROBECTL_PROBE",
    "PROBECTL_BOARD",
    "PROBECTL_CHIP",
    "PROBE_RS_PROBE",
    "PROBE_RS_CHIP",
    "PROBE_RS_ALLOW_ERASE_ALL",
    "PROBE_RS_CONFIG_PRESET",
    "EDEPLOY_BUILD",
    "EDEPLOY_PACKAGE",
    "EDEPLOY_BIN",
    "EDEPLOY_FEATURES",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """No machine-wide spec directory, board, project or lease leaks into a test, and probectl's inventory, leases
    and probe-rs are always temporary fakes: a test never opens the real bench."""
    for name in LEAKS:
        monkeypatch.delenv(name, raising=False)
    tmp = tmp_path_factory.mktemp("probectl")
    fake = tmp / "probe-rs"
    fake.write_text(f"#!{sys.executable}\nimport runpy; runpy.run_path({str(FAKE_PROBE_RS)!r}, run_name='__main__')\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PROBECTL_PROBE_RS", str(fake))
    monkeypatch.setenv("FAKE_PROBE_RS_WORLD", str(tmp / "world.json"))
    monkeypatch.setenv("FAKE_PROBE_RS_LOG", str(tmp / "probe-rs.log"))
    monkeypatch.setenv("FAKE_PROBE_RS_RUNS", str(tmp / "runs.jsonl"))
    monkeypatch.setenv("PROBECTL_DB", str(tmp / "bench.db"))
    monkeypatch.setenv("PROBECTL_STATE_DIR", str(tmp / "state"))
    (tmp / "world.json").write_text(json.dumps({"probes": [], "targets": {}}))


def write_settings(root: Path, edeploy: str = "") -> None:
    """The project's Cargo.toml: package `blinky`, probectl project `blinky`, and `[package.metadata.edeploy]`
    holding `specs = "specs"` followed by `edeploy` (more keys, then any sub-tables)."""
    (root / "Cargo.toml").write_text(
        '[package]\nname = "blinky"\n\n'
        '[package.metadata.probectl]\nproject = "blinky"\n\n'
        f'[package.metadata.edeploy]\nspecs = "specs"\n{edeploy}'
    )


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A firmware project, the working directory: a Cargo.toml naming its specs directory and its probectl project,
    with the spec `nrf52833`."""
    root = tmp_path / "blinky"
    (root / "specs").mkdir(parents=True)
    write_settings(root)
    (root / "specs" / "nrf52833.yaml").write_text(NRF52833)
    monkeypatch.chdir(root)
    return root


class Cargo:
    """The fake cargo's answers (see `fake_cargo.py`) and the calls it got."""

    def __init__(self, path: Path, log: Path) -> None:
        self.path = path
        self.log = log
        self.set(bins=["blinky"])

    def set(self, **world: Any) -> None:
        self.path.write_text(json.dumps(world))

    def calls(self) -> list[dict[str, Any]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture
def cargo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Cargo:
    """A fake `cargo` first on PATH, building one bin, `blinky`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "cargo"
    fake.write_text(
        f"#!{sys.executable}\nimport runpy; runpy.run_path({str(HERE / 'fake_cargo.py')!r}, run_name='__main__')\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    world = Cargo(tmp_path / "cargo.json", tmp_path / "cargo.log")
    monkeypatch.setenv("FAKE_CARGO", str(world.path))
    monkeypatch.setenv("FAKE_CARGO_LOG", str(world.log))
    return world


class PostBuild:
    """The fake post-build command (`command`, for the `post-build` setting; see `fake_post_build.py`) and the calls
    it got."""

    def __init__(self, log: Path) -> None:
        self.log = log
        self.command = [sys.executable, str(HERE / "fake_post_build.py")]

    def setting(self) -> str:
        return f"post-build = {json.dumps(self.command)}\n"

    def calls(self) -> list[dict[str, Any]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture
def post_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PostBuild:
    """The fake post-build command, logging its calls in a temporary file."""
    fake = PostBuild(tmp_path / "post-build.log")
    monkeypatch.setenv("FAKE_POST_BUILD_LOG", str(fake.log))
    monkeypatch.delenv("FAKE_POST_BUILD_EXIT", raising=False)
    return fake


class FakeBench:
    """A temporary inventory (`bench`, a probectl `Bench`) and what the fake probe-rs sees: probes on USB and the
    targets on their ports. Every probe is a `1209:0001` CMSIS-DAP probe."""

    def __init__(self, bench: Bench) -> None:
        self.bench = bench
        self.path = Path(os.environ["FAKE_PROBE_RS_WORLD"])
        self.world: dict[str, Any] = {"probes": [], "targets": {}}
        self.save()

    def save(self) -> None:
        self.path.write_text(json.dumps(self.world))

    def probe(self, name: str, serial: str, ports: int = 4, *, plugged: bool = True, manual: bool = False) -> None:
        """Add a probe to the inventory, plugged in unless `plugged` is False."""
        self.bench.inventory.add_probe(name, f"1209:0001:{serial}", ports=ports, manual=manual)
        if plugged:
            self.world["probes"].append(
                {
                    "name": "Fake CMSIS-DAP",
                    "vid": "1209",
                    "pid": "0001",
                    "serial": serial,
                    "interfaces": list(range(ports)),
                }
            )
            self.save()

    def board(
        self,
        name: str,
        chip: str,
        at: tuple[str, int] | None = None,
        labels: dict[str, str] | None = None,
        description: str = "",
        **target: Any,
    ) -> Board:
        """Add a board (placed at `at`, with `labels`), and a target on its port that `download` and `run` flash and
        `attach` reads. `target` sets its fields (`logs`, `locked`, …; see `fake_probe_rs.py`)."""
        board = self.bench.add_board(name, chip, at=at, profiles=labels or {}, description=description)
        if at is not None:
            serial = self.bench.inventory.probe(at[0]).selector.rsplit(":", 1)[1]
            self.world["targets"][self.selector(serial, at[1])] = {
                "chip": chip,
                "family": "nRF52",
                "device_id": None,
                **target,
            }
            self.save()
        return board

    @staticmethod
    def selector(serial: str, port: int) -> str:
        return f"1209:0001-{port}:{serial}"

    def runs(self) -> list[dict[str, Any]]:
        """The fake's `download`, `run` and `attach` calls: their arguments, environment and the locks held."""
        path = Path(os.environ["FAKE_PROBE_RS_RUNS"])
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def bench() -> Iterator[FakeBench]:
    """An empty fake bench: add probes and boards to it."""
    b = Bench.open()
    yield FakeBench(b)
    b.close()
