"""Shared fixtures for the plugin's own tests: isolated probectl state, a fake probe-rs, fake rigs, and git repos."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

#: A conftest defining `FileRig`, a fake rig that's connected while its marker file exists.
#: Every rig call is appended to `events.log`, so tests can check the lifecycle.
FAKE_RIGS = '''
import threading
from pathlib import Path

from pytest_hwi import Rig, rig_fixture

HERE = Path(__file__).parent
LOG = HERE / "events.log"


def log(*parts):
    with open(LOG, "a") as f:
        f.write(" ".join(parts) + "\\n")


class FileRig(Rig):
    """Connected while HERE/<name>.present exists. `setup` can connect it, optionally after a delay."""

    def __init__(self, name, *, settle_s=0.3, connects_on_setup=False, setup_delay=0.0, detect_raises=False):
        super().__init__(name, settle_s=settle_s)
        self.marker = HERE / f"{name}.present"
        self.connects_on_setup = connects_on_setup
        self.setup_delay = setup_delay
        self.detect_raises = detect_raises

    def detect(self):
        log("detect", self.name)
        if self.detect_raises and not self.marker.exists():
            raise OSError("probe gone")
        return self.marker.exists()

    def setup(self):
        log("setup", self.name)
        if self.connects_on_setup:
            threading.Timer(self.setup_delay, self.marker.touch).start()

    def open(self):
        log("open", self.name)
        return f"value-{self.name}"

    def close(self, value):
        log("close", value)
'''


#: The fake probe-rs probectl's own tests use, driven by a JSON world file.
FAKE_PROBE_RS = Path(__file__).parents[2] / "probectl" / "tests" / "fake_probe_rs.py"
#: The fake CMSIS-DAP link they use, driven by the same world.
FAKE_DAP = FAKE_PROBE_RS.with_name("fake_dap.py")


def _fake_dap_opener(world: Path, log: Path) -> Any:
    spec = importlib.util.spec_from_file_location("fake_dap", FAKE_DAP)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.opener(str(world), str(log))


class World:
    """What the fake probe-rs sees: probes on USB and the targets on their ports. Changes are written at once."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.probes: list[dict[str, Any]] = []
        self.targets: dict[str, dict[str, Any]] = {}
        self.save()

    def save(self) -> None:
        self.path.write_text(json.dumps({"probes": self.probes, "targets": self.targets}))

    def probe(self, serial: str, interfaces: list[int] | None = None) -> None:
        """Plug in a `1209:0001` probe; `interfaces` None means one interface with no number."""
        self.probes.append(
            {"name": "Fake CMSIS-DAP", "vid": "1209", "pid": "0001", "serial": serial, "interfaces": interfaces}
        )
        self.save()

    def target(self, selector: str, family: str, device_id: list[int] | None, *, chip: str | None = None) -> None:
        """Put a target on the port at `selector`; `device_id` None reads as APPROTECT."""
        self.targets[selector] = {"chip": chip, "family": family, "device_id": device_id}
        self.save()


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> World:
    """Keep leases and the inventory out of the real state and data dirs, point probectl at a fake probe-rs
    with an empty bench, and keep the machine's HWI_RIGS and probectl project out of the tests."""
    tmp = tmp_path_factory.mktemp("probectl")
    fake = tmp / "probe-rs"
    fake.write_text(f"#!{sys.executable}\nimport runpy; runpy.run_path({str(FAKE_PROBE_RS)!r}, run_name='__main__')\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PROBECTL_PROBE_RS", str(fake))
    monkeypatch.setenv("FAKE_PROBE_RS_WORLD", str(tmp / "world.json"))
    monkeypatch.setenv("FAKE_PROBE_RS_LOG", str(tmp / "probe-rs.log"))
    monkeypatch.setenv("PROBECTL_DB", str(tmp / "bench.db"))
    monkeypatch.setenv("PROBECTL_STATE_DIR", str(tmp / "state"))
    monkeypatch.delenv("PROBECTL_PROJECT", raising=False)
    monkeypatch.delenv("HWI_RIGS", raising=False)
    import probectl.dap

    monkeypatch.setattr(probectl.dap, "open_usb", _fake_dap_opener(tmp / "world.json", tmp / "probe-rs.log"))
    return World(tmp / "world.json")


class Bench:
    """A pytester project with fake rigs: write rigs and tests, connect rigs, read the event log."""

    def __init__(self, pytester: pytest.Pytester) -> None:
        self.pytester = pytester
        self.path: Path = pytester.path

    def conftest(self, body: str, subdir: str = ".") -> None:
        """Write a conftest: the fake rigs plus `body`."""
        directory = self.path / subdir
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "conftest.py").write_text(FAKE_RIGS + textwrap.dedent(body))

    def connect(self, *names: str, subdir: str = ".") -> None:
        """Mark rigs as connected."""
        for name in names:
            (self.path / subdir / f"{name}.present").touch()

    def events(self, subdir: str = ".") -> list[str]:
        """Return the logged rig calls, in order."""
        log = self.path / subdir / "events.log"
        return log.read_text().splitlines() if log.exists() else []


@pytest.fixture
def bench(pytester: pytest.Pytester) -> Bench:
    """A fake-rig project in a pytester directory."""
    return Bench(pytester)


#: Ignore patterns for a bench repo: the fake rigs' files and Python's caches.
GITIGNORE = "events.log\n*.present\n__pycache__/\n"


def run_git(cwd: Path, *args: str) -> str:
    """Run git in `cwd` with a throwaway identity, returning stripped stdout."""
    proc = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def git_commit_all(cwd: Path, message: str = "commit") -> str:
    """Commit everything in the repo at `cwd` and return the new commit hash."""
    run_git(cwd, "add", "-A")
    run_git(cwd, "commit", "-q", "--allow-empty", "-m", message)
    return run_git(cwd, "rev-parse", "HEAD")


def init_repo(cwd: Path) -> None:
    """Make `cwd` a git repository that ignores the bench's scratch files."""
    run_git(cwd, "init", "-q", "-b", "main")
    (cwd / ".gitignore").write_text(GITIGNORE)
