"""Talking to probe-rs: listing the probes on USB, the chip names it knows, the chip it detects on a port, and, for
probes probectl can't talk to directly (not CMSIS-DAP), the chip's vendors and device ID.

Everything goes through the `probe-rs` CLI (`$PROBECTL_PROBE_RS`, else `probe-rs` on `PATH`).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass

from probectl.chips import ARM, family_of
from probectl.errors import BenchError

#: How long one probe-rs command may take, in seconds.
TIMEOUT_S = 30.0

#: One line of `probe-rs list`: `[0]: ESP32-S3 CMSIS-DAP -- 1209:0001-0:CCBA971D17C8 (CMSIS-DAP)`, with
#: ` (inaccessible)` after it for a probe this user can't open.
LIST_RE = re.compile(
    r"^\[\d+\]: (?P<name>.*?) -- (?P<selector>\S+) \((?P<kind>[^)]*)\)(?P<inaccessible> \(inaccessible\))?\s*$"
)
#: A line of `probe-rs read` output: the words, after the address of the first in hex-table format (the default).
READ_LINE_RE = re.compile(r"^\s*(?:[0-9a-fA-F]+:\s)?\s*(?P<words>[0-9a-fA-F]{8}(?:\s+[0-9a-fA-F]{8})*)\s*$")
#: What probe-rs says when nothing answers on the port's SWD or JTAG lines.
NO_TARGET = ("no target responded", "did not respond to request", "no ack")
#: What probe-rs says when the probe can't be opened for lack of permission.
NO_PERMISSION = ("permission denied", "could not be opened", "access denied", "insufficient permissions")
#: What probe-rs says when another program has the probe open.
PROBE_BUSY = ("already in use", "is busy", "resource busy")
#: How probectl names permission problems with a probe.
PERMISSION_HINT = "this user needs read-write access to the probe's USB device (udev rules on Linux)"
#: A probe-rs selector: `VID:PID[-INTERFACE][:SERIAL]`.
SELECTOR_RE = re.compile(r"^(?P<vid>[0-9a-fA-F]{4}):(?P<pid>[0-9a-fA-F]{4})(?:-(?P<iface>\d+))?(?::(?P<serial>.+))?$")


class ProbeRsError(BenchError):
    """A probe-rs command failed, or probe-rs isn't installed."""


@dataclass(frozen=True)
class Selector:
    """A parsed probe-rs selector."""

    vid: str
    pid: str
    interface: int | None
    serial: str | None

    @classmethod
    def parse(cls, text: str) -> Selector:
        """Parse `VID:PID[-INTERFACE][:SERIAL]`, raising `ValueError` if it isn't one."""
        m = SELECTOR_RE.match(text.strip())
        if not m:
            raise ValueError(f"not a probe-rs selector: {text!r} (expected VID:PID:SERIAL)")
        iface = m["iface"]
        return cls(m["vid"].lower(), m["pid"].lower(), int(iface) if iface is not None else None, m["serial"])

    @property
    def base(self) -> str:
        """The selector without its interface number: what identifies the probe."""
        return f"{self.vid}:{self.pid}:{self.serial}" if self.serial else f"{self.vid}:{self.pid}"

    def __str__(self) -> str:
        iface = f"-{self.interface}" if self.interface is not None else ""
        serial = f":{self.serial}" if self.serial else ""
        return f"{self.vid}:{self.pid}{iface}{serial}"


@dataclass(frozen=True)
class ListedProbe:
    """One interface `probe-rs list` shows."""

    name: str
    selector: Selector
    kind: str
    #: probe-rs marks it inaccessible: this user can't open it (no permission on its USB device).
    inaccessible: bool = False


@dataclass(frozen=True)
class Attach:
    """What an attach on a port found: whether a target answered, and the chip probe-rs detected, if any."""

    answered: bool
    chip: str | None
    message: str
    #: The chip vendors probe-rs named in the target's debug components, when it didn't detect the chip.
    designers: tuple[str, ...] = ()


def device_id_from_words(words: list[int]) -> str | None:
    """A unique ID read as 32-bit words, as lowercase hex. None for an erased or unmapped read (all 0s or 1s)."""
    if not words or all(w == 0 for w in words) or all(w == 0xFFFFFFFF for w in words):
        return None
    return "".join(f"{w:08x}" for w in words)


def normalize_device_id(text: str) -> str:
    """Return a device ID as lowercase hex with no separators or `0x`, raising `ValueError` if it isn't hex."""
    cleaned = re.sub(r"[\s:_-]", "", text.strip().lower()).removeprefix("0x")
    if not cleaned or not re.fullmatch(r"[0-9a-f]+", cleaned):
        raise ValueError(f"not a hex device ID: {text!r}")
    return cleaned


class ProbeRs:
    """The probe-rs CLI."""

    def __init__(self, exe: str | None = None, timeout: float = TIMEOUT_S) -> None:
        self.exe = exe or os.environ.get("PROBECTL_PROBE_RS") or "probe-rs"
        self.timeout = timeout

    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        if shutil.which(self.exe) is None:
            raise ProbeRsError(f"probe-rs not found ({self.exe}); install it or set $PROBECTL_PROBE_RS")
        try:
            return subprocess.run(
                [self.exe, *args], capture_output=True, text=True, timeout=self.timeout, stdin=subprocess.DEVNULL
            )
        except subprocess.TimeoutExpired:
            raise ProbeRsError(f"probe-rs {args[0]} timed out after {self.timeout:g}s") from None

    def list_probes(self) -> list[ListedProbe]:
        """Return every probe interface on USB."""
        proc = self._run("list")
        found: list[ListedProbe] = []
        for line in proc.stdout.splitlines():
            m = LIST_RE.match(line.strip())
            if not m:
                continue
            try:
                selector = Selector.parse(m["selector"])
            except ValueError:
                continue
            found.append(ListedProbe(m["name"], selector, m["kind"], m["inaccessible"] is not None))
        if proc.returncode != 0 and not found:
            raise ProbeRsError(f"probe-rs list failed: {_last_line(proc)}")
        return found

    def detect(self, selector: str) -> str | None:
        """The chip probe-rs detects on the port at `selector`, if it detects one."""
        proc = self._run("info", "--probe", selector)
        m = re.search(r"Detected chip:\s*(\S+)", proc.stdout + proc.stderr)
        return m[1] if m else None

    def attach(self, selector: str) -> Attach:
        """Attach through the port at `selector` and say whether a target answered, and as what chip.

        When probe-rs doesn't detect the chip, its vendors come from `info --verbose`. Raises `ProbeRsError` when
        probe-rs fails some other way than nothing answering (no permission, a busy probe, output probectl doesn't
        recognize), so that a failure never reads as an empty port.
        """
        proc = self._run("info", "--probe", selector)
        text = proc.stdout + proc.stderr
        m = re.search(r"Detected chip:\s*(\S+)", text)
        if m:
            return Attach(True, m[1], "")
        _raise_for_probe(text, proc)
        verbose = self._run("info", "--verbose", "--probe", selector)
        vtext = verbose.stdout + verbose.stderr
        designers = _designers(vtext)
        if "could not automatically be determined" in text:
            return Attach(True, None, "chip not detected", designers)
        dp = re.search(r"^.*Debug Port:.*$", vtext, re.MULTILINE)
        if dp:
            return Attach(True, None, dp[0].strip(), designers)
        if _says(text, NO_TARGET):
            return Attach(False, None, "nothing answers")
        raise ProbeRsError(f"probe-rs info on {selector}: unrecognized output: {_last_line(proc) or 'none'}")

    def chip_list(self) -> list[str]:
        """Every chip name probe-rs knows (`probe-rs chip list`): the variants under each family header."""
        proc = self._run("chip", "list")
        names = [
            line.strip()
            for line in proc.stdout.splitlines()
            if line[:1].isspace() and line.strip() and not line.strip().endswith(":")
        ]
        if proc.returncode != 0 and not names:
            raise ProbeRsError(f"probe-rs chip list failed: {_last_line(proc)}")
        return names

    def read_words(self, selector: str, chip: str, address: int, words: int) -> list[int]:
        """Read `words` 32-bit words at `address`, attaching as `chip`."""
        proc = self._run("read", "--probe", selector, "--chip", chip, "b32", hex(address), str(words))
        values: list[int] = []
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                m = READ_LINE_RE.match(line)
                if m:
                    values += [int(w, 16) for w in m["words"].split()]
        if proc.returncode != 0 or len(values) < words:
            raise ProbeRsError(f"probe-rs read at {address:#x} failed: {_last_line(proc) or 'no data'}")
        return values[:words]

    def read_device_id(self, selector: str, chip: str) -> str | None:
        """Read the device ID of the chip on `selector`, attaching as `chip`. None if it can't be read, as for a
        family whose ID is read by a routine."""
        family = family_of(chip)
        if family is None or family.uid_kind != "address" or family.uid_address is None:
            return None
        try:
            words = self.read_words(selector, chip, family.uid_address, family.uid_words)
        except ProbeRsError:
            return None
        return device_id_from_words(words)


def _designers(info: str) -> tuple[str, ...]:
    """The chip vendors named as `Designer: ...` in `probe-rs info --verbose` output, in the order they appear.

    Arm designs the debug port and core components of every vendor's chips, so it isn't one of them.
    """
    found = (m.strip() for m in re.findall(r"Designer: ([^,)\n]+)", info))
    return tuple(dict.fromkeys(d for d in found if d != ARM))


def _says(text: str, phrases: tuple[str, ...]) -> bool:
    lower = text.lower()
    return any(p in lower for p in phrases)


def _raise_for_probe(text: str, proc: subprocess.CompletedProcess[str]) -> None:
    """Raise `ProbeRsError` if probe-rs couldn't use the probe at all: no permission, or another program has it."""
    if _says(text, NO_PERMISSION):
        raise ProbeRsError(f"no permission to open the probe: {PERMISSION_HINT} (probe-rs: {_last_line(proc)})")
    if _says(text, PROBE_BUSY):
        raise ProbeRsError(f"the probe is busy: another program has it open (probe-rs: {_last_line(proc)})")


def _last_line(proc: subprocess.CompletedProcess[str]) -> str:
    lines = [line.strip() for line in (proc.stderr + "\n" + proc.stdout).splitlines() if line.strip()]
    return lines[-1] if lines else ""
