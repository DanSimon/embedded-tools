"""The page's esp32-swd panel: what an esp32-swd probe reports about itself, read through esp32-swd's `swdprobe`
library, an optional dependency imported only when a panel asks. A probe is never read while probectl shows one of its
ports leased: see probectl's README, "Web UI", "esp32-swd probes"."""

from __future__ import annotations

import importlib
import threading
import time
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any

from probectl.bench import Bench
from probectl.inventory import Probe, port_lock
from probectl.locks import Holder, holder_name
from probectl.web.request import ApiError

#: The USB VID:PID esp32-swd probes share with other pid.codes test devices; swdprobe tells them apart.
VID_PID = "1209:0001"
#: What to install for the panel.
INSTALL = "install probectl[esp32-swd], on Python 3.12 or later, for this panel"
#: How long one read of a probe's status, targets, routes and polling serves its panel. The current is read anew on
#: every request.
STATUS_TTL_S = 5.0


def load() -> ModuleType | None:
    """Return the `swdprobe` module, or None if it can't be imported."""
    try:
        return importlib.import_module("swdprobe")
    except ImportError:
        return None


def is_candidate(probe: Probe) -> bool:
    """Return whether `probe`'s selector has esp32-swd's VID:PID, so that it may be one."""
    return probe.selector.lower().startswith(VID_PID + ":")


def serial_of(probe: Probe) -> str:
    """Return the serial in `probe`'s `VID:PID:SERIAL` selector."""
    return probe.selector.split(":", 2)[2]


def leased_port(bench: Bench, probe: Probe) -> tuple[str, Holder | None] | None:
    """Return the first of `probe`'s ports that probectl shows leased, with its holder, or None."""
    held = dict(bench.status())
    for n in range(probe.ports):
        lock = port_lock(probe.name, n)
        if lock in held:
            return probe.port_name(n), held[lock]
    return None


def route_warning(probe: Probe, routes: list[int]) -> str | None:
    """Warn when an interface isn't on its own port: probectl leases port N through interface N."""
    moved = [f"leases of {probe.port_name(n)} reach port {port}" for n, port in enumerate(routes) if port != n]
    if not moved:
        return None
    return f"probectl reaches port N through interface N: {', '.join(moved)}"


@dataclass
class _Panel:
    """What the server last read from one probe: swdprobe's `Probe` (None if not found), and the panel's JSON."""

    at: float
    probe: Any
    data: dict[str, Any]
    current: dict[str, Any] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


class Esp32Swd:
    """Reads esp32-swd probes for their panels, keeping each probe's last reading for `ttl` seconds."""

    def __init__(self, ttl: float = STATUS_TTL_S) -> None:
        self.ttl = ttl
        self._guard = threading.Lock()
        self._panels: dict[str, _Panel] = {}

    def _panel(self, name: str) -> _Panel:
        with self._guard:
            panel = self._panels.get(name)
            if panel is None:
                panel = self._panels[name] = _Panel(at=-self.ttl, probe=None, data={})
            return panel

    def panel(self, bench: Bench, probe: Probe) -> dict[str, Any]:
        """Return `probe`'s panel: `available` (swdprobe imports), `found` (an esp32-swd with its serial is on USB),
        `status`, `ports`, `polling`, `current`, `warning`, `errors` and `note`. While probectl shows one of its ports
        leased, `paused` names that port and its holder, and the rest is the last reading, not read again."""
        swd = load()
        base: dict[str, Any] = {"probe": probe.name, "available": swd is not None, "paused": None}
        if swd is None:
            return {**base, "found": False, "note": INSTALL}
        if not is_candidate(probe):
            return {**base, "found": False, "note": f"not an esp32-swd: its selector isn't {VID_PID}"}
        panel = self._panel(probe.name)
        leased = leased_port(bench, probe)
        if leased is not None:
            port, holder = leased
            who = holder_name(holder) if holder else None
            paused = {
                "port": port,
                "holder": holder,
                "text": f"paused while {port} is leased" + (f" by {who}" if who else ""),
            }
            return {**base, **panel.data, "current": panel.current, "paused": paused}
        with panel.lock:
            if time.monotonic() - panel.at >= self.ttl:
                panel.probe, panel.data = self._read(swd, probe)
                panel.at = time.monotonic()
                panel.current = None
            if panel.probe is not None and (panel.data.get("status") or {}).get("features", {}).get("current_monitor"):
                panel.current = self._current(swd, panel)
            elif panel.data.get("status"):
                panel.current = {"state": "none"}
            return {**base, **panel.data, "current": panel.current}

    def set_polling(self, bench: Bench, probe: Probe, port: int | None, on: bool) -> list[bool]:
        """Turn polling on `port` (every port for None) on or off, returning each port's polling afterwards. Raises
        `ApiError`: 409 while a port is leased or the probe is busy, 404 when it isn't on USB, 400 for a bad port."""
        swd = load()
        if swd is None:
            raise ApiError(400, INSTALL)
        if not is_candidate(probe):
            raise ApiError(400, f"probe {probe.name} isn't an esp32-swd")
        leased = leased_port(bench, probe)
        if leased is not None:
            raise ApiError(409, f"{leased[0]} is leased: polling can't be switched while a port is", leased[1])
        panel = self._panel(probe.name)
        with panel.lock:
            target = panel.probe or self._find(swd, probe)
            if target is None:
                raise ApiError(404, f"no esp32-swd with serial {serial_of(probe)} is on USB")
            try:
                polling = [bool(p) for p in target.set_polling(on, port)]
            except swd.InvalidPort as e:
                raise ApiError(400, str(e)) from None
            except swd.ProbeBusy as e:
                raise ApiError(409, f"in use: {e}") from None
            except swd.SwdProbeError as e:
                panel.at = -self.ttl
                raise ApiError(502, str(e)) from None
            if panel.data.get("ports"):
                panel.data["polling"] = polling
                for entry in panel.data["ports"]:
                    entry["polling"] = polling[entry["index"]] if entry["index"] < len(polling) else None
            return polling

    def _find(self, swd: ModuleType, probe: Probe) -> Any:
        """Return swdprobe's `Probe` for `probe`, or None if no esp32-swd on USB has its serial."""
        serial = serial_of(probe).upper()
        return next((p for p in swd.list_probes() if str(p.serial).upper() == serial), None)

    def _read(self, swd: ModuleType, probe: Probe) -> tuple[Any, dict[str, Any]]:
        """Read `probe`'s status, each port's target, its routes and polling: swdprobe's `Probe` (None if it isn't on
        USB) and the panel's JSON."""
        data: dict[str, Any] = {"found": False, "status": None, "ports": [], "polling": None, "warning": None}
        data["errors"] = errors = []
        data["read_at"] = time.time()
        try:
            target = self._find(swd, probe)
        except swd.SwdProbeError as e:
            errors.append(str(e))
            return None, data
        if target is None:
            data["note"] = f"no esp32-swd with serial {serial_of(probe)} is on USB"
            return None, data
        data["found"] = True
        try:
            status = target.status()
        except swd.ProbeBusy:
            data["note"] = "in use: another client, such as probe-rs, holds every interface of the probe"
            return target, data
        except swd.SwdProbeError as e:
            errors.append(str(e))
            return target, data
        routes = [int(r) for r in status.routes]
        data["status"] = {
            "firmware_version": status.firmware_version,
            "features": {
                "poll": status.poll,
                "current_monitor": status.current_monitor,
                "led": status.led,
                "port_leds": status.port_leds,
                "port_switching": status.port_switching,
                "multi_interface": status.multi_interface,
            },
            "port_count": status.port_count,
            "interfaces": status.interfaces,
            "selected_port": status.selected_port,
            "routes": routes,
        }
        data["warning"] = route_warning(probe, routes)
        try:
            polling: list[bool] | None = [bool(p) for p in target.polling()]
        except swd.SwdProbeError as e:
            polling = None
            errors.append(str(e))
        data["polling"] = polling
        for n in range(status.port_count):
            entry: dict[str, Any] = {
                "index": n,
                "port": probe.port_name(n),
                "interface": routes.index(n) if n in routes else None,
                "polling": polling[n] if polling is not None and n < len(polling) else None,
                "dpidr": None,
                "error": None,
            }
            if entry["interface"] is None:
                entry["target"] = "not routed"
            elif n == status.selected_port:
                entry["target"], entry["dpidr"] = status.target.name.lower(), status.dpidr
            else:
                entry.update(self._target(swd, target, n))
            data["ports"].append(entry)
        return target, data

    def _target(self, swd: ModuleType, target: Any, port: int) -> dict[str, Any]:
        """Ask `target` about the target on `port`, through the interface routed to it."""
        try:
            status = target.status(port)
        except swd.NotRouted:
            return {"target": "not routed"}
        except swd.ProbeBusy:
            return {"target": "in use"}
        except swd.SwdProbeError as e:
            return {"target": "error", "error": str(e)}
        return {"target": status.target.name.lower(), "dpidr": status.dpidr}

    def _current(self, swd: ModuleType, panel: _Panel) -> dict[str, Any]:
        """Read the current monitor's latest reading."""
        try:
            reading = panel.probe.current()
        except swd.ProbeBusy:
            return {"state": "in use"}
        except swd.ProbeNotFound as e:
            panel.at = -self.ttl
            return {"state": "error", "error": str(e)}
        except swd.SwdProbeError as e:
            return {"state": "error", "error": str(e)}
        state = reading.monitor.name.lower()
        if state != "ok":
            return {"state": state}
        return {
            "state": "ok",
            "sample": reading.sample,
            "age_ms": reading.age_ms,
            "current_ma": reading.current_ma,
            "bus_voltage_mv": reading.bus_voltage_mv,
            "power_mw": reading.power_mw,
        }
