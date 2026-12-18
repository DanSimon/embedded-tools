"""The HTTP server behind `probectl serve`: the request checks, routing to the API, JSON errors, and the static page.

Every `/api/` request must name an allowed host, carry `X-Probectl: 1`, and (for a write) be a POST with a JSON body,
so that a page on another site, open in the same browser, can't drive the server: see probectl's README, "Web UI".
"""

from __future__ import annotations

import ipaddress
import json
import socket
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from probectl.errors import BenchError, NotFound, NotPresent
from probectl.locks import Busy
from probectl.probe_rs import ProbeRsError
from probectl.web.api import ROUTES
from probectl.web.app import App
from probectl.web.request import ApiError, Request

#: The header every API request carries. A cross-site page can't send it without a CORS preflight, which the server
#: doesn't answer.
API_HEADER = "X-Probectl"
#: Host names that always reach the server from the machine itself.
LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})
#: The largest request body read, in bytes.
MAX_BODY = 1 << 20
#: The page's files, by path: the file in `probectl/web/static`, and its content type.
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
#: Headers on every response: nothing cached, sniffed or framed, and the page loads only its own files.
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}


def is_loopback(host: str) -> bool:
    """Return whether `host` (an address or `localhost`) only reaches this machine."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def host_name(header: str | None) -> str | None:
    """Return the name in a `Host` header, without its port and lowercased (`[::1]:7878` gives `::1`)."""
    if not header:
        return None
    header = header.strip().lower()
    if header.startswith("["):
        return header[1:].partition("]")[0]
    return header.rpartition(":")[0] if header.count(":") == 1 else header


class Server(ThreadingHTTPServer):
    """A threaded HTTP server for `app`, answering API requests for the hosts in `allowed`."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], app: App) -> None:
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, Handler)
        self.app = app
        self.allowed = LOOPBACK_NAMES | {address[0].lower()} | app.allowed_hosts

    @property
    def url(self) -> str:
        """The page's URL on the address the server listens on."""
        host, port = self.server_address[:2]
        assert isinstance(host, str)
        return f"http://[{host}]:{port}/" if ":" in host else f"http://{host}:{port}/"


class Handler(BaseHTTPRequestHandler):
    """Answers one connection's requests: the static page, or the API."""

    server: Server
    server_version = "probectl"
    sys_version = ""

    def do_GET(self) -> None:
        """Serve the page's files and the API's reads."""
        self._dispatch("GET")

    def do_POST(self) -> None:
        """Serve the API's writes."""
        self._dispatch("POST")

    def log_message(self, format: str, *args: Any) -> None:
        """Log nothing per request: `_dispatch` logs the writes."""

    def _dispatch(self, method: str) -> None:
        url = urlsplit(self.path)
        if not url.path.startswith("/api/"):
            self._static(method, url.path)
            return
        refusal = self._refusal(method)
        if refusal is not None:
            self._send_json(403, {"error": refusal})
            return
        status, data = self._answer(method, url.path, dict(parse_qsl(url.query)))
        if method == "POST":
            stamp = time.strftime("%H:%M:%S")
            print(f"{stamp} {method} {url.path} {status}", file=sys.stderr, flush=True)
        self._send_json(status, data)

    def _refusal(self, method: str) -> str | None:
        """Why an API request is refused, or None if it passes the checks."""
        name = host_name(self.headers.get("Host"))
        if name not in self.server.allowed:
            return f"this server doesn't answer to Host {self.headers.get('Host')!r}"
        if self.headers.get(API_HEADER) != "1":
            return f"API requests need the header {API_HEADER}: 1"
        if method == "POST":
            kind = (self.headers.get("Content-Type") or "").partition(";")[0].strip().lower()
            if kind != "application/json":
                return "a write needs a JSON body (Content-Type: application/json)"
        return None

    def _answer(self, method: str, path: str, query: dict[str, str]) -> tuple[int, Any]:
        """Run the route for `path`, returning the status and the JSON to send."""
        try:
            body = self._body() if method == "POST" else None
            for route in ROUTES:
                m = route.pattern.match(path)
                if m is None or route.method != method:
                    continue
                params = {k: unquote(v) for k, v in m.groupdict().items()}
                return 200, route.handler(self.server.app, Request(method, path, params, query, body))
            if any(route.pattern.match(path) for route in ROUTES):
                return 405, {"error": f"{method} isn't allowed on {path}"}
            return 404, {"error": f"no such API route: {path}"}
        except ApiError as e:
            return e.status, {"error": str(e), "holder": e.holder}
        except Busy as e:
            return 409, {"error": str(e), "holder": e.holders[0][1] if e.holders else None}
        except NotFound as e:
            return 404, {"error": str(e), "holder": None}
        except NotPresent as e:
            return 409, {"error": str(e), "holder": None}
        except ProbeRsError as e:
            return 502, {"error": str(e), "holder": None}
        except BenchError as e:
            return 400, {"error": str(e), "holder": None}
        except Exception as e:
            traceback.print_exc()
            return 500, {"error": f"internal error: {e}", "holder": None}

    def _body(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "bad Content-Length") from None
        if length > MAX_BODY:
            raise ApiError(400, "the body is too large")
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw or b"{}")
        except ValueError as e:
            raise ApiError(400, f"the body isn't JSON: {e}") from None

    def _static(self, method: str, path: str) -> None:
        if method != "GET" or path not in STATIC:
            self._send(404, b"not found\n", "text/plain; charset=utf-8")
            return
        name, kind = STATIC[path]
        self._send(200, resources.files("probectl.web").joinpath("static", name).read_bytes(), kind)

    def _send_json(self, status: int, data: Any) -> None:
        self._send(status, json.dumps(data).encode(), "application/json")

    def _send(self, status: int, body: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for header, value in SECURITY_HEADERS.items():
            self.send_header(header, value)
        self.end_headers()
        self.wfile.write(body)


def make_server(app: App, host: str = "127.0.0.1", port: int = 7878) -> Server:
    """Bind a server for `app` to `host`:`port` (0 picks a free port). Raises `OSError` if it can't bind."""
    return Server((host, port), app)
