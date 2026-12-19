"""`probectl serve`: a web page and JSON API over the bench's inventory, leases, scans and probes."""

from probectl.web.app import App
from probectl.web.server import make_server

__all__ = ["App", "make_server"]
