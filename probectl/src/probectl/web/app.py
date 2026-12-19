"""What the server's requests share: where the inventory and specs are, the cached `probe-rs list` and chip names,
the scans, and the esp32-swd panels' last readings."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from probectl.bench import Bench
from probectl.inventory import Inventory
from probectl.probe_rs import ListedProbe, ProbeRs, ProbeRsError
from probectl.specs import SpecDir
from probectl.web.esp32swd import Esp32Swd
from probectl.web.scans import Scans

#: How long one `probe-rs list` result serves every request: it enumerates USB, the slow part of a refresh.
LIST_TTL_S = 2.0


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
        self.scans = Scans()
        self.esp32swd = Esp32Swd()
        self._chips_lock = threading.Lock()
        self._chips: list[str] | None = None

    @property
    def specs(self) -> SpecDir:
        """Where the intake forms find specs."""
        return SpecDir.find(self.spec_dir)

    def chip_names(self) -> list[str]:
        """Return every chip name probe-rs knows, listed once for the server's life. Raises `ProbeRsError` if
        probe-rs can't list them (and lists them again next time)."""
        with self._chips_lock:
            if self._chips is None:
                self._chips = self.probe_rs.chip_list()
            return self._chips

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
