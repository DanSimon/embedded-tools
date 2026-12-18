"""The JSON API's routes. Each takes the `App` and the `Request`, and returns what to send as JSON, or raises."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from probectl.jsonout import board_json, probe_list_json
from probectl.web.app import App, Request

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
