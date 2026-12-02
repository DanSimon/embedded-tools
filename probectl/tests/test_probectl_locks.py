"""Tests for `Locks`: namespaced names, sorted fixed sets, pools, waiting, dead holders and status."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

import pytest

from probectl import Busy, Locks, Overlap, Pool

HOLDER = {"pid": 4242, "host": "bench", "project": "acme", "purpose": "testing"}


def test_names_are_namespaced() -> None:
    locks = Locks()
    with pytest.raises(ValueError, match="namespace/name"):
        locks.acquire(["plain"], {})
    with pytest.raises(ValueError):
        locks.acquire(["port/../x"], {})
    locks.acquire(["port/swd4.0", "rig/nrf52833"], {})
    assert sorted(locks.held) == ["port/swd4.0", "rig/nrf52833"]
    assert (locks.directory / "port" / "swd4.0.lock").exists()
    locks.release()


def test_busy_names_holder_and_releases_partial() -> None:
    other = Locks()
    other.acquire(["port/b"], HOLDER)
    mine = Locks()
    with pytest.raises(Busy, match="port/b is in use by pid 4242 on bench, project acme, purpose testing"):
        mine.acquire(["port/a", "port/b", "port/c"], {})
    assert mine.held == []
    Locks().acquire(["port/a"], {})  # released again
    other.release()


def test_failed_acquire_keeps_earlier_locks() -> None:
    mine = Locks()
    mine.acquire(["port/a"], {})
    other = Locks()
    other.acquire(["port/c"], HOLDER)
    with pytest.raises(Busy):
        mine.acquire(["port/b", "port/c"], {})
    assert mine.held == ["port/a"]
    mine.release()
    other.release()


def test_wait_for_fixed_lock() -> None:
    other = Locks()
    other.acquire(["port/a"], HOLDER)
    threading.Timer(0.2, other.release).start()
    waits: list[str] = []
    mine = Locks()
    start = time.monotonic()
    mine.acquire(["port/a"], {}, wait=True, on_wait=lambda what, holders: waits.append(what))
    assert waits == ["port/a"] and time.monotonic() - start < 5
    mine.release()


def test_pool_takes_first_free_option() -> None:
    other = Locks()
    other.acquire(["port/x.0"], HOLDER)
    pool = Pool("acme board", (("a", frozenset({"port/x.0"})), ("b", frozenset({"port/x.1"}))))
    mine = Locks()
    assert mine.acquire(["rig/r"], {}, pools=[pool]) == {"acme board": "b"}
    assert sorted(mine.held) == ["port/x.1", "rig/r"]
    mine.release()
    other.release()


def test_pool_busy_names_every_holder() -> None:
    other = Locks()
    other.acquire(["port/x.0", "port/x.1"], HOLDER)
    pool = Pool("acme nrf54l15 board", (("a", frozenset({"port/x.0"})), ("b", frozenset({"port/x.1"}))))
    mine = Locks()
    with pytest.raises(Busy, match=r"no free acme nrf54l15 board: port/x.0 is in use by pid 4242.*; port/x.1 is in"):
        mine.acquire(["rig/r"], {}, pools=[pool])
    assert mine.held == []  # the fixed lock was released too
    other.release()


def test_pool_wait_retries_without_holding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("probectl.locks.POOL_RETRY_S", 0.05)
    other = Locks()
    other.acquire(["port/x.0"], HOLDER)
    pool = Pool("board", (("a", frozenset({"port/x.0"})),))
    seen: list[str] = []
    mine = Locks()

    def on_wait(what: str, holders: object) -> None:
        seen.append(what)
        # While waiting for the pool, the fixed lock isn't held: a third client can take it.
        third = Locks()
        third.acquire(["rig/r"], {})
        third.release()
        threading.Timer(0.1, other.release).start()

    assert mine.acquire(["rig/r"], {}, pools=[pool], wait=True, on_wait=on_wait) == {"board": "a"}
    assert seen == ["board"]
    mine.release()


def _pool(label: str, *keys: str, group: str | None = "board") -> Pool:
    """A pool of the boards `keys`, each on a port lock named after it."""
    return Pool(label, tuple((k, frozenset({f"port/{k}"})) for k in keys), group)


def test_grouped_pools_get_options_of_their_own() -> None:
    """Pools of one group never share a lock: a later pool's only option makes an earlier one take its next."""
    mine = Locks()
    chosen = mine.acquire([], {}, pools=[_pool("loose", "b", "a"), _pool("strict", "b")])
    assert chosen == {"loose": "a", "strict": "b"}
    assert sorted(mine.held) == ["port/a", "port/b"]
    mine.release()
    # Without a group (or in other groups), pools may share a lock, as before.
    chosen = mine.acquire([], {}, pools=[_pool("x", "b", "a", group=None), _pool("y", "b", group=None)])
    assert chosen == {"x": "b", "y": "b"} and mine.held == ["port/b"]
    mine.release()
    chosen = mine.acquire([], {}, pools=[_pool("x", "b", "a"), _pool("y", "b", group="probe")])
    assert chosen == {"x": "b", "y": "b"}
    mine.release()


def test_grouped_pools_that_cant_fit_raise_overlap() -> None:
    mine = Locks()
    with pytest.raises(Overlap, match="no third of its own: a, b are also wanted for the first and the second"):
        mine.acquire(
            ["rig/r"], {}, pools=[_pool("first", "a", "b"), _pool("second", "b", "a"), _pool("third", "a", "b")]
        )
    assert mine.held == []


def test_grouped_pools_busy_and_wait() -> None:
    """With another client on the option one pool needs, the pools are busy (or waited for), not overlapping."""
    other = Locks()
    other.acquire(["port/a"], HOLDER)
    pools = [_pool("loose", "b", "a"), _pool("strict", "b")]
    mine = Locks()
    with pytest.raises(Busy, match="no free loose: port/a is in use by pid 4242"):
        mine.acquire(["rig/r"], {}, pools=pools)
    assert mine.held == []
    threading.Timer(0.2, other.release).start()
    waits: list[str] = []
    chosen = mine.acquire(["rig/r"], {}, pools=pools, wait=True, on_wait=lambda what, holders: waits.append(what))
    assert chosen == {"loose": "a", "strict": "b"} and waits == ["loose"]
    mine.release()


def test_status_shows_held_locks_only() -> None:
    held = Locks()
    held.acquire(["port/swd4.0", "rig/a"], HOLDER)
    released = Locks()
    released.acquire(["port/swd4.1"], HOLDER)
    released.release()
    assert [name for name, _ in Locks().status()] == ["port/swd4.0", "rig/a"]
    assert Locks().status()[0][1] == HOLDER
    held.release()
    assert Locks().status() == []


def test_dead_holder_frees_lock() -> None:
    code = (
        "import time; from probectl import Locks; l = Locks(); l.acquire(['port/a'], {'pid': 1}); "
        "print('ok', flush=True); time.sleep(60)"
    )
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=os.environ.copy())
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "ok"
        assert [n for n, _ in Locks().status()] == ["port/a"]
        with pytest.raises(Busy):
            Locks().acquire(["port/a"], {})
    finally:
        proc.kill()
        proc.wait()
    assert Locks().status() == []  # its JSON is left behind, but the lock is free
    Locks().acquire(["port/a"], {})
