"""The JSON shapes of probectl's `--json` output, shared by the CLI and `probectl serve`."""

from __future__ import annotations

from typing import Any

from probectl.bench import Bench
from probectl.inventory import Board, Probe
from probectl.locks import Holder
from probectl.probe_rs import ListedProbe
from probectl.scan import PortResult, ScanReport


def probe_json(probe: Probe) -> dict[str, Any]:
    """Return a probe's inventory entry."""
    return {
        "name": probe.name,
        "selector": probe.selector,
        "ports": probe.ports,
        "manual": probe.manual,
        "description": probe.description,
        "tags": sorted(probe.tags),
    }


def board_json(board: Board) -> dict[str, Any]:
    """Return a board's inventory entry, with its placement."""
    placement = board.placement
    return {
        "name": board.name,
        "chip": board.chip,
        "dpidr": board.dpidr,
        "device_code": board.device_code,
        "flash_kb": board.flash_kb,
        "device_id": board.device_id,
        "description": board.description,
        "spec": board.spec,
        "tags": sorted(board.tags),
        "placement": None
        if placement is None
        else {
            "probe": placement.probe,
            "port": placement.port,
            "port_name": placement.port_name,
            "placed_at": placement.placed_at,
            "verified_at": placement.verified_at,
        },
    }


def lease_json(held: dict[str, Holder | None], lock: str) -> dict[str, Any]:
    """Return whether `lock` is in `held`, and its holder."""
    return {"held": lock in held, "holder": held.get(lock)}


def probe_status_json(bench: Bench, probe: Probe, held: dict[str, Holder | None]) -> dict[str, Any]:
    """Return a probe with whether it's on USB and, per port, its board and lease."""
    ports = []
    for n in range(probe.ports):
        board = bench.inventory.board_at(probe.name, n)
        lock = f"port/{probe.port_name(n)}"
        ports.append({"port": probe.port_name(n), "board": board.name if board else None, **lease_json(held, lock)})
    present = None if bench.probe_rs_error else bench.is_present(probe)
    return {**probe_json(probe), "present": present, "port_status": ports}


def undeclared(bench: Bench) -> dict[str, list[ListedProbe]]:
    """Return the probes `probe-rs list` shows that the inventory doesn't declare, by selector."""
    declared = {p.selector.lower() for p in bench.probes()}
    found: dict[str, list[ListedProbe]] = {}
    for entry in bench.listed():
        if entry.selector.base.lower() not in declared:
            found.setdefault(entry.selector.base, []).append(entry)
    return found


def unknown_json(unknown: dict[str, list[ListedProbe]]) -> list[dict[str, Any]]:
    """Return probes on USB that aren't in the inventory: selector, name and interface count."""
    return [
        {"selector": base, "name": entries[0].name, "interfaces": len(entries)} for base, entries in unknown.items()
    ]


def probe_list_json(bench: Bench, held: dict[str, Holder | None]) -> dict[str, Any]:
    """Return what `probectl probe list --all --json` prints: probes with their ports, probes on USB that aren't in
    the inventory, and unplaced boards."""
    probes = bench.probes()
    bench.listed()
    return {
        "inventory": str(bench.inventory.path),
        "probes": [probe_status_json(bench, p, held) for p in probes],
        "unknown": unknown_json(undeclared(bench)),
        "unplaced": [board_json(b) for b in bench.boards() if b.placement is None],
        "probe_rs_error": bench.probe_rs_error,
    }


def port_result_json(r: PortResult) -> dict[str, Any]:
    """Return one port of a scan report, with what was read for a board left to identify."""
    data: dict[str, Any] = {
        "port": r.port,
        "outcome": r.outcome,
        "message": r.message,
        "board": r.board,
        "spec": r.spec,
        "changes": r.changes,
        "locked": r.locked,
        "rebooted": r.rebooted,
    }
    if r.found is not None:
        ident = r.found.identity
        data["read"] = {
            "dpidr": ident.dpidr,
            "vendor": ident.vendor,
            "device_code": ident.device_code,
            "family": ident.family,
            "line": ident.line,
            "lines": list(ident.lines),
            "flash_kb": ident.flash_kb,
            "package": ident.package,
            "pins": ident.pins,
            "core": ident.core,
            "chip": r.found.attach.chip,
            "device_id": r.found.device_id,
        }
        data["chip"] = r.found.chip
        data["candidates"] = list(r.found.candidates)
        data["suggested_name"] = r.found.suggested_name
    return data


def scan_json(report: ScanReport, dry_run: bool) -> dict[str, Any]:
    """Return what `probectl scan --json` prints."""
    return {
        "dry_run": dry_run,
        "added": report.added,
        "resized": [{"name": name, "ports": count, "was": was} for name, was, count in report.resized],
        "ports": [port_result_json(r) for r in report.ports],
        "absent": [{"name": p.name, "selector": p.selector} for p in report.absent],
        "unknown": unknown_json(report.unknown),
        "needs_attention": [r.port for r in report.needs_attention],
        "errors": [r.port for r in report.errors],
        "probe_rs_error": report.probe_rs_error,
        "warnings": report.warnings,
    }
