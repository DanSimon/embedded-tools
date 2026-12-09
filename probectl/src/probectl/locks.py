"""Exclusive locks: one `flock`ed file per namespaced name (`port/swd4.0`, `rig/nrf52833`), in this user's lock
directory, so they exclude every client this user runs on the machine.

Fixed sets are taken in one sorted pass, so clients can't deadlock. Pools ("any one of these") are tried without
blocking, only once the fixed set is held, and a client never blocks while it holds a pool pick. Pools of one group
in one call get picks that share no lock.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from probectl.errors import BenchError
from probectl.paths import lock_dir
from probectl.support import unsupported

#: What each part of a lock name (`namespace/name`) may contain.
PART_RE = re.compile(r"[A-Za-z0-9_+\-][A-Za-z0-9_.+\-]*")
#: How long a client waiting for a pool sleeps between tries, in seconds.
POOL_RETRY_S = 0.5

#: What a lock file holds while its lock is taken: who took it.
Holder = dict[str, Any]
#: Called before waiting: what's being waited for, and the locks in the way with their holders.
OnWait = Callable[[str, list[tuple[str, Holder | None]]], None]


def check_name(name: str) -> str:
    """Return `name` if it's a valid `namespace/name` lock name, else raise `ValueError`."""
    parts = name.split("/")
    if len(parts) != 2 or not all(PART_RE.fullmatch(p) for p in parts):
        raise ValueError(f"invalid lock name {name!r}: expected namespace/name, using letters, digits and _.+-")
    return name


def describe_holder(holder: Holder | None) -> str:
    """Describe who holds a lock, from what they wrote into the lock file."""
    if not holder:
        return "another process (no details recorded)"
    first = f"pid {holder.get('pid', '?')}"
    if holder.get("host"):
        first += f" on {holder['host']}"
    parts = [first]
    for key in ("project", "purpose", "repo", "worktree", "started"):
        if holder.get(key):
            parts.append(f"{key} {holder[key]}")
    return ", ".join(parts)


def holder_info(*, purpose: str | None = None, repo: str | None = None, worktree: str | None = None) -> Holder:
    """Return what a client records about itself in the locks it holds. Empty fields are left out."""
    info: Holder = {"pid": os.getpid(), "host": socket.gethostname()}
    for key, value in (("purpose", purpose), ("repo", repo), ("worktree", worktree)):
        if value:
            info[key] = value
    info["started"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    return info


def _git(cwd: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def repo_and_worktree(start: Path | None = None) -> tuple[str, str]:
    """Return the repo and the worktree that `start` (default the current directory) is in, as holders record them.

    The worktree is the git worktree's top folder, and the repo the folder of its common git directory, so every
    worktree of a repo records the same repo. Outside git, both are `start`.
    """
    here = start or Path.cwd()
    worktree = _git(here, "rev-parse", "--show-toplevel") or str(here)
    common = _git(here, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return (str(Path(common).parent) if common else worktree), worktree


def holder_name(holder: Holder) -> str | None:
    """Name who holds a lock in a few words: the folder name of the holder's repo (or the project an older client
    recorded), or None if it recorded neither."""
    if holder.get("repo"):
        return Path(str(holder["repo"])).name
    return str(holder["project"]) if holder.get("project") else None


class Busy(BenchError):
    """A lock (or every option of a pool) is held by someone else."""

    def __init__(self, what: str, holders: Sequence[tuple[str, Holder | None]], *, pool: bool = False) -> None:
        self.what = what
        self.holders = list(holders)
        if pool:
            details = "; ".join(f"{name} is in use by {describe_holder(h)}" for name, h in self.holders)
            text = f"no free {what}: {details}"
        else:
            text = f"{what} is in use by {describe_holder(self.holders[0][1] if self.holders else None)}"
        super().__init__(text)


class Overlap(BenchError):
    """Pools of one group in one call can't each get an option of their own: too few options between them."""


@dataclass(frozen=True)
class Pool:
    """Take any one of `options`: each is a key (what the caller gets back) and the lock names it needs.

    Pools with the same `group` in one `acquire` get options that share no lock (two board pools, two boards). Pools
    without a group, or of other groups, may share locks with them and with the fixed set.
    """

    label: str
    options: tuple[tuple[str, frozenset[str]], ...]
    group: str | None = None


def _read_holder(fh: IO[str]) -> Holder | None:
    try:
        fh.seek(0)
        data = json.loads(fh.read() or "null")
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class Locks:
    """The locks one client holds. Not thread-safe; one per client."""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory or lock_dir()
        self._held: dict[str, IO[str]] = {}

    @property
    def held(self) -> list[str]:
        """Names of the locks held, in the order they were taken."""
        return list(self._held)

    def _path(self, name: str) -> Path:
        namespace, part = check_name(name).split("/")
        return self.directory / namespace / f"{part}.lock"

    def acquire(
        self,
        names: Iterable[str],
        holder: Holder,
        *,
        pools: Sequence[Pool] = (),
        wait: bool = False,
        on_wait: OnWait | None = None,
    ) -> dict[str, str]:
        """Lock every name in `names`, then one option of each pool. Returns each pool's label and chosen key.

        Names already held are skipped. Pools of one group get options that share no lock: the first such choice
        that's free, in the pools' order and each pool's option order. Raises `Overlap` if no such choice exists even
        with every lock free. Without `wait`, a held lock (or pools with no free choice) raises `Busy`, after releasing
        what this call took. With it, a fixed lock is waited for, and the pools are retried after releasing everything
        this call took. `on_wait` is called once before each kind of wait.
        """
        fixed = sorted({check_name(n) for n in names})
        for pool in pools:
            if not pool.options:
                raise ValueError(f"pool {pool.label} has no options")
            for _, option in pool.options:
                for n in option:
                    check_name(n)
        _check_assignable(pools)
        warned: set[str] = set()
        while True:
            taken: list[str] = []
            try:
                for name in fixed:
                    if name not in self._held:
                        self._take(name, holder, wait=wait, on_wait=on_wait)
                        taken.append(name)
                blockers: dict[int, dict[str, Holder | None]] = {}
                chosen = self._take_pools(pools, 0, {}, holder, taken, blockers)
                if chosen is not None:
                    return chosen
                stuck = max(blockers, default=0)
                label, holders = pools[stuck].label, list(blockers.get(stuck, {}).items())
                if not wait:
                    raise Busy(label, holders, pool=True)
                self.release(taken)
                taken = []
                if on_wait is not None and label not in warned:
                    on_wait(label, holders)
                warned.add(label)
                time.sleep(POOL_RETRY_S)
            except BaseException:
                self.release(taken)
                raise

    def _take_pools(
        self,
        pools: Sequence[Pool],
        index: int,
        claimed: dict[str, frozenset[str]],
        holder: Holder,
        taken: list[str],
        blockers: dict[int, dict[str, Holder | None]],
    ) -> dict[str, str] | None:
        """Take one free option of each pool from `index` on, without blocking, backtracking over earlier choices.

        `claimed` holds the locks earlier picks took, by group. Returns each pool's label and key, with the locks in
        `taken`, or None, having taken nothing, with the locks held by others in `blockers`, by pool index.
        """
        if index == len(pools):
            return {}
        pool = pools[index]
        for key, option in pool.options:
            if pool.group is not None and option & claimed.get(pool.group, frozenset()):
                continue
            mine: list[str] = []
            try:
                for name in sorted(option):
                    if name not in self._held:
                        if not self._take(name, holder, wait=False, on_wait=None, raise_busy=False):
                            blockers.setdefault(index, {})[name] = self.holder_of(name)
                            break
                        mine.append(name)
                else:
                    more = claimed
                    if pool.group is not None:
                        more = {**claimed, pool.group: claimed.get(pool.group, frozenset()) | option}
                    rest = self._take_pools(pools, index + 1, more, holder, taken, blockers)
                    if rest is not None:
                        taken.extend(mine)
                        return {pool.label: key, **rest}
            except BaseException:
                self.release(mine)
                raise
            self.release(mine)
        return None

    def _take(self, name: str, holder: Holder, *, wait: bool, on_wait: OnWait | None, raise_busy: bool = True) -> bool:
        _check_platform()
        import fcntl

        path = self._path(name)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(path, "a+")  # noqa: SIM115 - held until release()
        except PermissionError as e:
            raise BenchError(
                f"can't open lock file {path}: {e.strerror}. Leases are per user, and a lock directory shared "
                "between accounts isn't supported"
            ) from None
        try:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                current = _read_holder(fh)
                if not wait:
                    if not raise_busy:
                        fh.close()
                        return False
                    raise Busy(name, [(name, current)]) from None
                if on_wait is not None:
                    on_wait(name, [(name, current)])
                fcntl.flock(fh, fcntl.LOCK_EX)
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps(holder))
            fh.flush()
        except BaseException:
            fh.close()
            raise
        self._held[name] = fh
        return True

    def release(self, names: Iterable[str] | None = None) -> None:
        """Release the named locks (every held lock, by default). Names not held are ignored."""
        for name in list(self._held) if names is None else list(names):
            fh = self._held.pop(name, None)
            if fh is None:
                continue
            try:
                fh.seek(0)
                fh.truncate()
            except OSError:
                pass
            fh.close()  # closing the file drops the flock

    def holder_of(self, name: str) -> Holder | None:
        """Return who holds `name` right now, or None if it's free (or the holder recorded nothing)."""
        if name in self._held:
            return _read_holder(self._held[name])
        return _probe(self._path(name))[1]

    def status(self) -> list[tuple[str, Holder | None]]:
        """Return every lock someone holds right now, with its holder, sorted by name."""
        found: list[tuple[str, Holder | None]] = []
        if not self.directory.is_dir():
            return found
        for path in sorted(self.directory.glob("*/*.lock")):
            name = f"{path.parent.name}/{path.name.removesuffix('.lock')}"
            if name in self._held:
                found.append((name, _read_holder(self._held[name])))
                continue
            held, holder = _probe(path)
            if held:
                found.append((name, holder))
        return found

    def __enter__(self) -> Locks:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def _check_assignable(pools: Sequence[Pool]) -> None:
    """Raise `Overlap` if the pools of some group can't each get an option of its own, even with every lock free.

    Names the first pool that doesn't fit next to the ones before it, and those of its group it overlaps.
    """
    for end in range(1, len(pools) + 1):
        if _fits(pools[:end], 0, {}):
            continue
        pool = pools[end - 1]
        mine = frozenset().union(*(option for _, option in pool.options))
        others = [
            p.label for p in pools[: end - 1] if p.group == pool.group and any(option & mine for _, option in p.options)
        ]
        keys = [key for key, _ in pool.options]
        wanted = f"{keys[0]} is" if len(keys) == 1 else f"{', '.join(keys)} are"
        raise Overlap(
            f"no {pool.label} of its own: {wanted} also wanted for the {' and the '.join(others)} in the same "
            "lease, and each gets its own"
        )


def _fits(pools: Sequence[Pool], index: int, claimed: dict[str, frozenset[str]]) -> bool:
    """Whether pools from `index` on can each get an option sharing no lock with another pick of its group."""
    if index == len(pools):
        return True
    pool = pools[index]
    if pool.group is None:
        return _fits(pools, index + 1, claimed)
    used = claimed.get(pool.group, frozenset())
    return any(
        not option & used and _fits(pools, index + 1, {**claimed, pool.group: used | option})
        for _, option in pool.options
    )


def _check_platform() -> None:
    """Raise `BenchError` on a platform without `flock` (Windows), where probectl imports but takes no lock."""
    reason = unsupported("probectl")
    if reason is not None:
        raise BenchError(reason)


def _probe(path: Path) -> tuple[bool, Holder | None]:
    """Whether the lock at `path` is held, and its holder. Doesn't take the lock while it looks free.

    A cleanly released lock file is empty, so only a non-empty one (just taken, or left by a dead holder) is
    checked with a brief shared lock.
    """
    _check_platform()
    import fcntl

    try:
        fh = open(path)  # noqa: SIM115 - closed below
    except FileNotFoundError:
        return False, None
    with fh:
        holder = _read_holder(fh)
        if holder is None:
            return False, None
        try:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True, holder
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False, None
