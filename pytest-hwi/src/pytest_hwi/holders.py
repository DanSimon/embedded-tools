"""Describing locks and the sessions holding them, for the listing, the check and the messages of a run."""

from __future__ import annotations

import socket
from collections.abc import Sequence
from datetime import datetime

from probectl import Holder, holder_name


def lock_text(name: str) -> str:
    """A lock name for people: `rig/a` is "rig a", `port/swd4.1` is "port swd4.1"."""
    namespace, _, part = name.partition("/")
    return f"{namespace} {part}" if part else name


def held_text(holder: Holder | None) -> str:
    """Who holds a lock, briefly: `held by pid 4242 (acme, pytest-hwi rigs nrf54l15) since 14:02`."""
    if not holder:
        return "held by another process (no details recorded)"
    text = f"held by pid {holder.get('pid', '?')}"
    host = holder.get("host")
    if host and host != socket.gethostname():
        text += f" on {host}"
    details = [d for d in (holder_name(holder), holder.get("purpose")) if d]
    if details:
        text += f" ({', '.join(details)})"
    since = _since(holder.get("started"))
    if since:
        text += f" since {since}"
    return text


def blockers_text(blockers: Sequence[tuple[str, Holder | None]]) -> str:
    """The held locks in the way, with their holders: `port swd4.1 held by pid 4242 ...; rig a held by ...`."""
    return "; ".join(f"{lock_text(name)} {held_text(holder)}" for name, holder in blockers)


def _since(started: object) -> str | None:
    """When a lock was taken, as `14:02` today or `2026-11-10 14:02` before."""
    if not isinstance(started, str):
        return None
    try:
        when = datetime.strptime(started, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return started
    if when.date() == datetime.now(when.tzinfo).date():
        return when.strftime("%H:%M")
    return when.strftime("%Y-%m-%d %H:%M")
