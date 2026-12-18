"""What the server's requests share: where the inventory and specs are, the cached `probe-rs list`, and the API's
request and error types."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from probectl.bench import Bench
from probectl.inventory import Inventory
from probectl.locks import Holder
from probectl.probe_rs import ListedProbe, ProbeRs, ProbeRsError

#: How long one `probe-rs list` result serves every request: it enumerates USB, the slow part of a refresh.
LIST_TTL_S = 2.0


class ApiError(Exception):
    """An API request failed: the HTTP status to answer with, the message, and who holds a busy port."""

    def __init__(self, status: int, message: str, holder: Holder | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.holder = holder


@dataclass
class Request:
    """One API request: its path's parameters, its query string, and its JSON body (None for a GET)."""

    method: str
    path: str
    params: dict[str, str] = field(default_factory=dict)
    query: dict[str, str] = field(default_factory=dict)
    body: Any = None

    def field(self, name: str, kind: type, *, default: Any = ..., optional: bool = False) -> Any:
        """Return the body's `name`, checked to be a `kind` (or None, when `optional`).

        Raises `ApiError` (400) if the body isn't an object, or the field is missing without a default or has
        another type.
        """
        if not isinstance(self.body, dict):
            raise ApiError(400, "the body must be a JSON object")
        if name not in self.body or (self.body[name] is None and optional):
            if default is ...:
                raise ApiError(400, f"missing field {name!r}")
            return default
        value = self.body[name]
        if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
            raise ApiError(400, f"field {name!r} must be a {kind.__name__}")
        return value


class CachedProbeRs(ProbeRs):
    """probe-rs whose `list_probes` result, or failure, is reused for `ttl` seconds, by every thread."""

    def __init__(self, ttl: float = LIST_TTL_S) -> None:
        super().__init__()
        self.ttl = ttl
        self._lock = threading.Lock()
        self._at = -math.inf
        self._listed: list[ListedProbe] = []
        self._error: str | None = None

    def list_probes(self) -> list[ListedProbe]:
        """Return every probe interface on USB, as `probe-rs list` showed them at most `ttl` seconds ago."""
        with self._lock:
            if time.monotonic() - self._at >= self.ttl:
                try:
                    self._listed, self._error = super().list_probes(), None
                except ProbeRsError as e:
                    self._listed, self._error = [], str(e)
                self._at = time.monotonic()
            listed, error = list(self._listed), self._error
        if error is not None:
            raise ProbeRsError(error)
        return listed


class App:
    """The state `probectl serve` keeps between requests.

    `db` and `locks_dir` default to the user's inventory and lock directory; `spec_dir` to `$BOARDSPEC_DIR`.
    `allowed_hosts` are hostnames, beyond loopback and the address served on, that API requests may name in `Host`.
    """

    def __init__(
        self,
        *,
        db: Path | None = None,
        locks_dir: Path | None = None,
        spec_dir: str | None = None,
        allowed_hosts: Iterable[str] = (),
    ) -> None:
        self.db = db
        self.locks_dir = locks_dir
        self.spec_dir = spec_dir
        self.allowed_hosts = frozenset(h.lower() for h in allowed_hosts)
        self.probe_rs = CachedProbeRs()

    @contextmanager
    def bench(self, *, create: bool = False, fresh: bool = False) -> Iterator[Bench]:
        """Open the inventory for one request and close it afterwards: SQLite connections don't cross threads.

        Without `create`, a missing inventory reads as empty. With `fresh`, `probe-rs list` runs anew rather than
        from the shared cache, as a scan needs.
        """
        probe_rs = ProbeRs() if fresh else self.probe_rs
        bench = Bench(Inventory(self.db, create=create), locks_dir=self.locks_dir, probe_rs=probe_rs)
        try:
            yield bench
        finally:
            bench.close()
