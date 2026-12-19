"""A stand-in for esp32-swd's `swdprobe` library: the part of its API the esp32-swd panel uses, over canned probes
that record every call. `test_web.py` checks it against the real library when that's installed."""

from __future__ import annotations

import enum
import sys
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any


class SwdProbeError(Exception):
    pass


class ProbeNotFound(SwdProbeError):
    pass


class ProbeBusy(SwdProbeError):
    pass


class InvalidPort(SwdProbeError, ValueError):
    pass


class NotRouted(InvalidPort):
    pass


class ProtocolError(SwdProbeError):
    pass


class FirmwareTooOld(ProtocolError):
    pass


class TargetState(enum.Enum):
    UNKNOWN = 0
    ABSENT = 1
    PRESENT = 2


class MonitorState(enum.Enum):
    NONE = 0
    ABSENT = 1
    OK = 2


@dataclass(frozen=True)
class CurrentReading:
    monitor: MonitorState
    sample: int
    age_ms: int
    bus_voltage_mv: float | None
    current_ma: float | None
    power_mw: float | None


@dataclass(frozen=True)
class Status:
    firmware_version: str
    poll: bool
    current_monitor: bool
    led: bool
    port_leds: bool
    port_count: int
    selected_port: int
    target: TargetState
    dpidr: int | None
    polling: bool
    port_switching: bool
    multi_interface: bool
    interfaces: int
    routes: tuple[int, ...]


#: The fields of the real classes the panel reads.
USED_FIELDS = {
    "Status": [f for f in Status.__dataclass_fields__],
    "CurrentReading": [f for f in CurrentReading.__dataclass_fields__],
}
#: The real `Probe`'s methods the panel calls, with the parameters it passes.
USED_METHODS = {"status": ["port"], "polling": [], "set_polling": ["on", "port"], "current": []}
#: Every exception the panel catches.
ERRORS = ["SwdProbeError", "ProbeNotFound", "ProbeBusy", "InvalidPort", "NotRouted", "FirmwareTooOld"]


@dataclass
class FakeProbe:
    """A probe with `routes[n]` interface n's port, a target per port (`(state, dpidr)`), and a current monitor
    (None: none in its build). `busy` ports' interfaces are held by another client; `busy_all` holds every one."""

    serial: str
    routes: tuple[int, ...] = (0, 1, 2, 3)
    port_count: int = 4
    targets: dict[int, tuple[TargetState, int | None]] = field(default_factory=dict)
    polled: list[bool] = field(default_factory=lambda: [True] * 4)
    current_ma: float | None = 12.5
    monitor: MonitorState = MonitorState.OK
    busy: set[int] = field(default_factory=set)
    busy_all: bool = False
    polling_supported: bool = True
    calls: list[tuple[str, Any]] = field(default_factory=list)

    @property
    def interfaces(self) -> int:
        return len(self.routes)

    def _free(self) -> int:
        free = [port for port in self.routes if port not in self.busy]
        if self.busy_all or not free:
            raise ProbeBusy(f"probe {self.serial} is in use")
        return free[0]

    def status(self, port: int | None = None) -> Status:
        self.calls.append(("status", port))
        if port is None:
            port = self._free()
        elif port not in self.routes:
            raise NotRouted(f"no interface is routed to port {port}")
        elif port in self.busy or self.busy_all:
            raise ProbeBusy(f"port {port}'s interface is in use")
        state, dpidr = self.targets.get(port, (TargetState.ABSENT, None))
        return Status(
            firmware_version="0.4.0",
            poll=True,
            current_monitor=self.current_ma is not None,
            led=True,
            port_leds=False,
            port_count=self.port_count,
            selected_port=port,
            target=state,
            dpidr=dpidr,
            polling=self.polled[port],
            port_switching=self.port_count > self.interfaces,
            multi_interface=self.interfaces > 1,
            interfaces=self.interfaces,
            routes=self.routes,
        )

    def polling(self) -> list[bool]:
        self.calls.append(("polling", None))
        self._free()
        if not self.polling_supported:
            raise FirmwareTooOld("the firmware can't switch polling: update the firmware")
        return list(self.polled)

    def set_polling(self, on: bool, port: int | None = None) -> list[bool]:
        self.calls.append(("set_polling", (on, port)))
        self._free()
        if port is not None and not 0 <= port < self.port_count:
            raise InvalidPort(f"invalid port {port}")
        for n in range(self.port_count) if port is None else [port]:
            self.polled[n] = on
        return list(self.polled)

    def current(self) -> CurrentReading:
        self.calls.append(("current", None))
        self._free()
        if self.current_ma is None or self.monitor is not MonitorState.OK:
            monitor = MonitorState.NONE if self.current_ma is None else self.monitor
            return CurrentReading(monitor, 0, 0, None, None, None)
        return CurrentReading(MonitorState.OK, 7, 120, 3300.0, self.current_ma, 3.3 * self.current_ma)


class FakeSwdProbe(ModuleType):
    """The `swdprobe` module, finding `probes` on USB."""

    def __init__(self, probes: list[FakeProbe]) -> None:
        super().__init__("swdprobe")
        self.probes = probes
        self.listings = 0
        for cls in [*map(globals().get, ERRORS), ProtocolError, TargetState, MonitorState, CurrentReading, Status]:
            setattr(self, cls.__name__, cls)

    def list_probes(self) -> list[FakeProbe]:
        self.listings += 1
        return list(self.probes)

    def reads(self) -> int:
        """How many times the panel has touched USB: listings plus calls to any probe."""
        return self.listings + sum(len(p.calls) for p in self.probes)


def install(monkeypatch: Any, *probes: FakeProbe) -> FakeSwdProbe:
    """Make `import swdprobe` give a fake finding `probes`."""
    module = FakeSwdProbe(list(probes))
    monkeypatch.setitem(sys.modules, "swdprobe", module)
    return module
