"""The server's scans: one at a time, in a worker thread, with the last one's report kept for the intake forms."""

from __future__ import annotations

import threading
import time
import traceback
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from probectl.bench import Bench
from probectl.inventory import Board
from probectl.jsonout import board_json, port_result_json, scan_json
from probectl.locks import holder_info
from probectl.scan import (
    ExistingBoard,
    Found,
    Identify,
    NewBoard,
    PortResult,
    ScanReport,
    board_candidates,
    describe_chip,
    scan,
    scan_targets,
)
from probectl.web.request import ApiError

if TYPE_CHECKING:
    from probectl.web.app import App

#: What the server's scans and identifies record as their purpose in the port leases they take.
PURPOSE = "probectl serve scan"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


@dataclass(frozen=True)
class ReadTarget:
    """The target an identify form was for, as the scan read it."""

    device_id: str | None
    dpidr: int | None
    device_code: int | None

    def same(self, found: Found) -> bool:
        """Return whether `found` is this target: the same device ID, or with no readable ID, the same DPIDR and
        device code."""
        if self.device_id is not None:
            return found.device_id == self.device_id
        ident = found.identity
        return found.device_id is None and (ident.dpidr, ident.device_code) == (self.dpidr, self.device_code)


def answer_if_same(target: ReadTarget, answer: NewBoard | ExistingBoard) -> Identify:
    """Return an identify callback that gives `answer` for `target`, and skips any other target."""

    def identify(found: Found, _boards: list[Board]) -> NewBoard | ExistingBoard | None:
        return answer if target.same(found) else None

    return identify


@dataclass
class ScanRun:
    """One scan the server ran: what it was asked to scan, its results so far, and its report once done."""

    only: list[str]
    clear_empty: bool
    started: str = field(default_factory=_now)
    #: running, done or failed
    state: str = "running"
    ports: list[PortResult] = field(default_factory=list)
    report: ScanReport | None = None
    finished: str | None = None
    error: str | None = None


def port_json(bench: Bench, r: PortResult) -> dict[str, Any]:
    """Return a port's scan result as `scan --json` gives it, plus, for a port to identify, what was read as phrases
    (`described`) and the existing boards the target could be (`boards`)."""
    data = port_result_json(r)
    if r.outcome == "identify" and r.found is not None:
        data["described"] = describe_chip(r.found)
        data["boards"] = [board_json(b) for b in board_candidates(bench, r.found)]
    return data


class Scans:
    """The server's scan worker and the last scan. A scan and an identify never run at the same time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        #: "scan" or "identify" while one runs.
        self._busy: str | None = None
        self.last: ScanRun | None = None

    def _claim(self, what: str) -> None:
        if self._busy == "scan":
            raise ApiError(409, "a scan is running: wait for it to finish")
        if self._busy == "identify":
            raise ApiError(409, "an identify is running: try again in a moment")
        self._busy = what

    def start(self, app: App, only: Sequence[str], clear_empty: bool) -> None:
        """Start a scan of `only` (every port if empty) in a worker thread.

        Raises `ApiError` (409) while a scan or identify runs, and `BenchError` if `only` names an unknown probe or
        port.
        """
        with app.bench() as bench:
            scan_targets(bench, only)
        with self._lock:
            self._claim("scan")
            run = self.last = ScanRun(list(only), clear_empty)
        threading.Thread(target=self._run, args=(app, run), name="probectl-scan", daemon=True).start()

    def _run(self, app: App, run: ScanRun) -> None:
        def progress(r: PortResult) -> None:
            with self._lock:
                run.ports.append(r)

        try:
            with app.bench(create=True, fresh=True) as bench:
                report = scan(
                    bench,
                    run.only,
                    clear_empty=run.clear_empty,
                    holder=holder_info(purpose=PURPOSE),
                    progress=progress,
                )
        except Exception as e:
            traceback.print_exc()
            with self._lock:
                run.state, run.error, run.finished = "failed", str(e), _now()
                self._busy = None
            return
        with self._lock:
            run.report, run.ports, run.state, run.finished = report, report.ports, "done", _now()
            self._busy = None

    def json(self, app: App) -> dict[str, Any]:
        """Return the running or last scan: its state, its port results so far, and its report once done."""
        with self._lock:
            run = self.last
            if run is None:
                return {"state": "none", "ports": [], "report": None}
            state, ports, report = run.state, list(run.ports), run.report
            data = {
                "state": state,
                "only": run.only,
                "clear_empty": run.clear_empty,
                "started": run.started,
                "finished": run.finished,
                "error": run.error,
            }
        with app.bench() as bench:
            data["ports"] = [port_json(bench, r) for r in ports]
        if report is not None:
            data["report"] = {**scan_json(report, False), "ports": data["ports"]}
        else:
            data["report"] = None
        return data

    def identify(
        self, app: App, port: str, target: ReadTarget, answer: NewBoard | ExistingBoard
    ) -> tuple[PortResult, list[str]]:
        """Identify the target on `port`, which the last scan left to identify, as `answer`, through a scan of that
        port alone. Replaces the port's entry in the last scan's report, and returns its new result and the scan's
        warnings.

        Raises `ApiError`: 409 while a scan or identify runs, when the last scan has no such port to identify, when
        the port is held (with its holder), or when the target isn't the one the form was for; 502 if probe-rs
        can't list the probes.
        """
        with self._lock:
            self._claim("identify")
            run = self.last
            try:
                index = _identify_index(run, port)
            except ApiError:
                self._busy = None
                raise
        try:
            with app.bench(create=True, fresh=True) as bench:
                report = scan(
                    bench, [port], identify=answer_if_same(target, answer), holder=holder_info(purpose=PURPOSE)
                )
                if report.probe_rs_error:
                    raise ApiError(502, f"can't scan: {report.probe_rs_error}")
                if not report.ports:
                    raise ApiError(409, f"{port}: its probe isn't on USB")
                result = report.ports[0]
                if result.outcome == "held":
                    holder = dict(bench.status()).get(f"port/{port}")
                    raise ApiError(409, f"{port} is {result.message}", holder)
            if result.outcome == "skipped":
                raise ApiError(409, f"the target on {port} changed since the scan: scan again")
            if result.outcome == "blocked":
                raise ApiError(409, result.message)
            with self._lock:
                assert run is not None and run.report is not None
                run.report.ports[index] = result
            if result.outcome != "identified":
                raise ApiError(409, f"the target on {port} changed since the scan: {result.message}")
            return result, report.warnings
        finally:
            with self._lock:
                self._busy = None


def _identify_index(run: ScanRun | None, port: str) -> int:
    """The index of `port` in `run`'s report, if the port is left to identify there."""
    if run is not None and run.report is not None:
        for i, r in enumerate(run.report.ports):
            if r.port == port and r.outcome == "identify":
                return i
    raise ApiError(409, f"the last scan left no {port} to identify: scan again")
