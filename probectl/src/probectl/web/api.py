"""The JSON API's routes. Each takes the `App` and the `Request`, and returns what to send as JSON, or raises."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from boardspec import SpecError, load_specs
from probectl.inventory import check_name, check_tags
from probectl.jsonout import board_json, probe_json, probe_list_json
from probectl.locks import holder_info
from probectl.scan import ExistingBoard, NewBoard
from probectl.specs import CHIP_FACT, check_spec, fits
from probectl.web.app import App
from probectl.web.request import ApiError, Request
from probectl.web.scans import ReadTarget, port_json

Handler = Callable[[App, Request], Any]


@dataclass(frozen=True)
class Route:
    """A method and path pattern (`{name}` matches one path segment), and the function that answers it."""

    method: str
    pattern: re.Pattern[str]
    handler: Handler


ROUTES: list[Route] = []


def route(method: str, path: str) -> Callable[[Handler], Handler]:
    """Register the decorated function as the answer to `method` on `path`."""
    pattern = re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", path) + "$")

    def register(handler: Handler) -> Handler:
        ROUTES.append(Route(method, pattern, handler))
        return handler

    return register


@route("GET", "/api/bench")
def get_bench(app: App, req: Request) -> dict[str, Any]:
    """Return the bench: `probectl probe list --all --json`, plus every board, the held leases as `probectl status
    --json` gives them, and warnings."""
    with app.bench() as bench:
        leases = bench.status()
        data = probe_list_json(bench, dict(leases))
        data["boards"] = [board_json(b) for b in bench.boards()]
        data["leases"] = [{"lock": name, "holder": holder} for name, holder in leases]
        data["warnings"] = (
            [f"can't tell which probes are on USB: {bench.probe_rs_error}"] if bench.probe_rs_error else []
        )
        return data


def _strings(req: Request, name: str) -> list[str]:
    """The body's `name`, a list of strings (empty when missing)."""
    value: list[object] = req.field(name, list, default=[], optional=True)
    if not all(isinstance(v, str) for v in value):
        raise ApiError(400, f"field {name!r} must be a list of strings")
    return [str(v) for v in value]


def _tags(req: Request) -> frozenset[str]:
    """The body's `tags`: a list of tags, or one string of space-separated tags."""
    value = req.body.get("tags") if isinstance(req.body, dict) else None
    if isinstance(value, str):
        return check_tags(value.split())
    return check_tags(_strings(req, "tags"))


def _number(req: Request, name: str) -> int | None:
    """The body's `name`: a number, or a string of one (`0x...` for hex), or None when missing or empty."""
    value = req.field(name, object, default=None, optional=True)
    if value is None or value == "":
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip(), 0)
        except ValueError:
            pass
    raise ApiError(400, f"field {name!r} must be a number (0x... for hex)")


def _text(req: Request, name: str) -> str | None:
    """The body's `name`, a string, stripped; None when missing or empty."""
    value = req.field(name, str, default=None, optional=True)
    return value.strip() or None if value is not None else None


def _spec_warning(app: App, spec: str | None, chip: str) -> list[str]:
    """Check `spec` for a `chip` board as `probectl board add` does: a spec for another chip is a `BenchError`, one
    that can't be checked a warning."""
    if spec is None:
        return []
    warning = check_spec(spec, chip, app.specs)
    return [f"{warning}; stored it anyway"] if warning else []


@route("POST", "/api/scans")
def post_scan(app: App, req: Request) -> dict[str, Any]:
    """Start a scan of `only` (probes or ports; every port if empty), with `clear_empty` as `scan --clear-empty`."""
    only = _strings(req, "only")
    clear_empty = req.field("clear_empty", bool, default=False)
    app.scans.start(app, only, clear_empty)
    return app.scans.json(app)


@route("GET", "/api/scans/current")
def get_scan(app: App, req: Request) -> dict[str, Any]:
    """Return the running or last scan."""
    return app.scans.json(app)


@route("POST", "/api/identify")
def post_identify(app: App, req: Request) -> dict[str, Any]:
    """Identify a port the last scan left to identify: `kind` new (with the new board's fields) or existing (with
    the board's `name`), for the target with `device_id`, `dpidr` and `device_code` that the form was for."""
    port = req.field("port", str)
    target = ReadTarget(_text(req, "device_id"), _number(req, "dpidr"), _number(req, "device_code"))
    kind = req.field("kind", str)
    name = req.field("name", str).strip()
    warnings: list[str] = []
    answer: NewBoard | ExistingBoard
    with app.bench() as bench:
        if kind == "new":
            chip = req.field("chip", str).strip()
            if not chip:
                raise ApiError(400, "a board needs a chip")
            check_name("board", name)
            if name in {b.name for b in bench.boards()}:
                raise ApiError(400, f"board {name} already exists")
            spec = _text(req, "spec")
            warnings += _spec_warning(app, spec, chip)
            answer = NewBoard(name, chip, _text(req, "description") or "", spec, _tags(req))
        elif kind == "existing":
            bench.inventory.board(name)
            answer = ExistingBoard(name)
        else:
            raise ApiError(400, "field 'kind' must be new or existing")
    result, scan_warnings = app.scans.identify(app, port, target, answer)
    with app.bench() as bench:
        return {"port": port_json(bench, result), "warnings": warnings + scan_warnings}


@route("POST", "/api/boards")
def post_board(app: App, req: Request) -> dict[str, Any]:
    """Add a board, as `probectl board add`, placing it on `port` if given."""
    name = req.field("name", str).strip()
    chip = req.field("chip", str).strip()
    if not chip:
        raise ApiError(400, "a board needs a chip")
    spec = _text(req, "spec")
    port = _text(req, "port")
    fields = {
        "dpidr": _number(req, "dpidr"),
        "device_code": _number(req, "device_code"),
        "flash_kb": _number(req, "flash_kb"),
        "device_id": _text(req, "device_id"),
        "description": _text(req, "description") or "",
        "tags": _tags(req),
    }
    warnings = _spec_warning(app, spec, chip)
    with app.bench(create=True) as bench:
        board = bench.add_board(
            name,
            chip,
            at=bench.inventory.port(port) if port else None,
            holder=holder_info(purpose="probectl serve board add"),
            spec=spec,
            **fields,
        )
        return {"board": board_json(board), "warnings": warnings}


@route("POST", "/api/probes")
def post_probe(app: App, req: Request) -> dict[str, Any]:
    """Add a probe, as `probectl probe add`."""
    name = req.field("name", str).strip()
    selector = req.field("selector", str).strip()
    ports = req.field("ports", int, default=1)
    manual = req.field("manual", bool, default=False)
    description = _text(req, "description") or ""
    tags = _tags(req)
    with app.bench(create=True) as bench:
        probe = bench.inventory.add_probe(
            name, selector, ports=ports, manual=manual, description=description, tags=tags
        )
        return {"probe": probe_json(probe)}


@route("GET", "/api/specs")
def get_specs(app: App, req: Request) -> dict[str, Any]:
    """Return the specs whose `probe.chip` is `chip` (every spec without `chip`), with their descriptions."""
    where = app.specs
    if where.path is None:
        return {"dir": None, "specs": [], "skipped": [], "warning": f"no specs to offer: {where.why}"}
    chip = req.query.get("chip", "").strip()
    try:
        loaded = load_specs(where.path)
    except SpecError as e:
        raise ApiError(400, str(e)) from None
    specs = [s for s in loaded.specs if not chip or fits(s, chip)]
    return {
        "dir": str(where.path),
        "specs": [
            {"name": s.name, "chip": s.get(CHIP_FACT), "description": s.get("board.description") or ""} for s in specs
        ],
        "skipped": [e.brief() for e in loaded.errors],
        "warning": None,
    }


#: The most chip names one `GET /api/chips` returns.
MAX_CHIPS = 200


@route("GET", "/api/chips")
def get_chips(app: App, req: Request) -> dict[str, Any]:
    """Return probe-rs's chip names that start with `prefix`, case ignored, and how many more there are."""
    prefix = req.query.get("prefix", "").strip().lower()
    names = [n for n in app.chip_names() if n.lower().startswith(prefix)]
    return {"chips": names[:MAX_CHIPS], "more": max(0, len(names) - MAX_CHIPS)}


@route("GET", "/api/probes/{name}/esp32-swd")
def get_esp32swd(app: App, req: Request) -> dict[str, Any]:
    """Return the esp32-swd panel of probe `name`: its status, ports, routes, polling and current."""
    with app.bench() as bench:
        return app.esp32swd.panel(bench, bench.inventory.probe(req.params["name"]))


@route("POST", "/api/probes/{name}/esp32-swd/polling")
def post_esp32swd_polling(app: App, req: Request) -> dict[str, Any]:
    """Turn polling `on` or off on `port` (a port number), or on every port without one."""
    port = req.field("port", int, default=None, optional=True)
    on = req.field("on", bool)
    with app.bench() as bench:
        probe = bench.inventory.probe(req.params["name"])
        return {"polling": app.esp32swd.set_polling(bench, probe, port, on)}
