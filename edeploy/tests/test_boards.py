"""Choosing the bench board for a spec (only boards with the spec, of the spec's chip, with the tags asked for), a
caller's lease, and edeploy's own lease, against a temporary inventory and probectl's fake probe-rs."""

from __future__ import annotations

import threading
import time

import pytest

from edeploy import Busy, EdeployError, boards
from edeploy_fixtures import *  # noqa: F403
from edeploy_fixtures import FakeBench
from probectl import holder_info

CHIP = "nRF52833_xxAA"
SPEC = "nrf52833"


def find(bench: FakeBench, tags: tuple[str, ...] = ()) -> list[boards.Candidate]:
    return boards.candidates(bench.bench, SPEC, CHIP, tags)


def test_one_board_with_the_spec(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4")
    bench.board("nrf52833-3", CHIP, at=("swd4", 0), spec=SPEC)
    [found] = find(bench)
    assert (found.board.name, found.port, found.holder) == ("nrf52833-3", "swd4.0", None)
    assert boards.choose([found]) is found


def test_a_board_of_the_chip_without_the_spec_is_never_chosen(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4")
    bench.board("nrf52833-3", CHIP, at=("swd4", 0))
    bench.board("other-3", CHIP, at=("swd4", 1), spec="other")
    with pytest.raises(EdeployError) as e:
        find(bench)
    assert str(e.value) == (
        "no board with the spec nrf52833 is on a probe that's on USB. Set a board wired as the spec says: "
        "probectl board set BOARD --spec nrf52833"
    )


def test_tags_narrow_the_candidates(bench: FakeBench) -> None:
    """Only boards with every tag asked for are candidates; with none, the error names the boards that have the spec
    and the command that tags one."""
    bench.probe("swd4", "SER4")
    bench.board("a", CHIP, at=("swd4", 0), spec=SPEC, tags={"erase"})
    bench.board("b", CHIP, at=("swd4", 1), spec=SPEC, tags={"erase", "clock"})
    assert [c.board.name for c in find(bench, ("erase",))] == ["a", "b"]
    assert [c.board.name for c in find(bench, ("clock", "erase"))] == ["b"]
    with pytest.raises(EdeployError) as e:
        find(bench, ("audio", "erase"))
    assert str(e.value) == (
        "no board with the spec nrf52833 tagged audio, erase is on a probe that's on USB (a, b have the spec). Set a "
        "board wired as the spec says: probectl board set BOARD --spec nrf52833 --tag audio --tag erase"
    )


def test_boards_that_cant_be_used_are_named(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4", plugged=False)
    bench.probe("bench", "MAN1", manual=True)
    bench.board("a", CHIP, spec=SPEC)
    bench.board("b", CHIP, at=("swd4", 1), spec=SPEC)
    bench.board("c", CHIP, at=("bench", 0), spec=SPEC)
    with pytest.raises(EdeployError) as e:
        find(bench)
    assert (
        "(a isn't placed on a probe; b is on swd4.1, whose probe isn't on USB; c is on bench.0, a manual probe)"
        in str(e.value)
    )


def test_a_board_with_the_spec_of_another_chip_is_an_error(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4")
    bench.board("nrf52833-3", CHIP, at=("swd4", 0), spec=SPEC)
    bench.board("nrf52840-1", "nRF52840_xxAA", at=("swd4", 1), spec=SPEC)
    with pytest.raises(EdeployError) as e:
        find(bench)
    assert str(e.value) == (
        "board nrf52840-1 has the spec nrf52833, but its chip is nRF52840_xxAA and the spec's probe.chip is "
        "nRF52833_xxAA: fix the board's spec (probectl board set nrf52840-1 --spec …) or the spec"
    )


def test_chip_names_compare_without_case(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4")
    bench.board("nrf52833-3", "nrf52833_xxaa", at=("swd4", 0), spec=SPEC)
    assert [c.board.name for c in find(bench)] == ["nrf52833-3"]


def test_several_boards(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4")
    bench.board("b", CHIP, at=("swd4", 1), spec=SPEC)
    bench.board("a", CHIP, at=("swd4", 0), spec=SPEC)
    found = find(bench)
    assert [c.board.name for c in found] == ["a", "b"]
    with pytest.raises(EdeployError, match=r"several boards fit \(a, b\): name one with --board"):
        boards.choose(found)
    assert boards.choose(found, lambda options: options[1]).board.name == "b"


def test_a_candidate_shows_who_holds_it(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4")
    bench.board("a", CHIP, at=("swd4", 0), spec=SPEC)
    with bench.bench.lease_board("a", holder_info(purpose="a test suite")):
        [found] = find(bench)
    assert found.holder is not None and found.holder["purpose"] == "a test suite"


def test_named(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4")
    bench.probe("gone", "SER9", plugged=False)
    bench.board("a", CHIP, at=("swd4", 0), spec=SPEC)
    bench.board("other", CHIP, at=("swd4", 1), spec="nrf52840")
    bench.board("bare", CHIP, at=("swd4", 2))
    bench.board("away", CHIP, at=("gone", 0), spec=SPEC)
    assert boards.named(bench.bench, "a", SPEC, CHIP).port == "swd4.0"
    with pytest.raises(EdeployError, match="board other has the spec nrf52840, not nrf52833"):
        boards.named(bench.bench, "other", SPEC, CHIP)
    with pytest.raises(EdeployError, match=r"board bare has no spec.*probectl board set bare --spec nrf52833"):
        boards.named(bench.bench, "bare", SPEC, CHIP)
    with pytest.raises(EdeployError, match=r"board a isn't tagged erase:.*probectl board set a --tag erase"):
        boards.named(bench.bench, "a", SPEC, CHIP, ["erase"])
    with pytest.raises(EdeployError, match=r"can't use board away: away is on gone\.0, whose probe isn't on USB"):
        boards.named(bench.bench, "away", SPEC, CHIP)
    with pytest.raises(EdeployError, match="no board nope in the inventory"):
        boards.named(bench.bench, "nope", SPEC, CHIP)
    with pytest.raises(EdeployError, match=r"probe\.chip is nRF52840_xxAA:"):
        boards.named(bench.bench, "a", SPEC, "nRF52840_xxAA")


def lease_env(board: str | None) -> dict[str, str]:
    env = {"PROBECTL_PORT": "swd4.0", "PROBE_RS_PROBE": "1209:0001-0:SER4"}
    return {**env, "PROBECTL_BOARD": board} if board else env


def test_no_caller_lease(bench: FakeBench) -> None:
    assert boards.borrowed(bench.bench, SPEC, CHIP, environ={}) is None


def test_a_caller_lease_of_a_board_with_the_spec(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4")
    bench.board("a", CHIP, at=("swd4", 0), spec=SPEC)
    got = boards.borrowed(bench.bench, SPEC, CHIP, environ=lease_env("a"))
    assert got is not None
    assert (got.board.name, got.selector, got.env) == ("a", "1209:0001-0:SER4", {})


def test_a_caller_lease_must_be_of_a_board_with_the_spec_chip_and_tags(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4")
    bench.board("bare", CHIP, at=("swd4", 0))
    bench.board("c40", "nRF52840_xxAA", at=("swd4", 1), spec=SPEC)
    bench.board("a", CHIP, at=("swd4", 2), spec=SPEC)
    with pytest.raises(EdeployError, match="board bare has no spec"):
        boards.borrowed(bench.bench, SPEC, CHIP, environ=lease_env("bare"))
    with pytest.raises(EdeployError, match="its chip is nRF52840_xxAA"):
        boards.borrowed(bench.bench, SPEC, CHIP, environ=lease_env("c40"))
    with pytest.raises(EdeployError, match="board a isn't tagged erase"):
        boards.borrowed(bench.bench, SPEC, CHIP, ["erase"], environ=lease_env("a"))
    with pytest.raises(EdeployError, match="the leased board: no board gone in the inventory"):
        boards.borrowed(bench.bench, SPEC, CHIP, environ=lease_env("gone"))


def test_a_caller_lease_of_a_port_with_no_board(bench: FakeBench) -> None:
    with pytest.raises(EdeployError) as e:
        boards.borrowed(bench.bench, SPEC, CHIP, environ=lease_env(None))
    assert str(e.value) == (
        "running under a lease of port swd4.0 with no board recorded on it: edeploy flashes only a board with the "
        "spec nrf52833. Lease the board instead (probectl run --board NAME -- …)"
    )
    with pytest.raises(EdeployError, match="PROBE_RS_PROBE isn't set"):
        boards.borrowed(bench.bench, SPEC, CHIP, environ={"PROBECTL_PORT": "swd4.0"})


def test_the_lease_is_held_in_the_block(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4")
    board = bench.board("a", CHIP, at=("swd4", 0), spec=SPEC)
    with boards.leased(bench.bench, board, holder_info(purpose="edeploy test")) as got:
        assert got.selector == "1209:0001-0:SER4"
        assert got.env["PROBECTL_BOARD"] == "a"
        assert [name for name, _ in bench.bench.status()] == ["port/swd4.0"]
    assert bench.bench.status() == []


def test_a_board_in_use(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4")
    board = bench.board("a", CHIP, at=("swd4", 0), spec=SPEC)
    held = bench.bench.lease_board("a", holder_info(purpose="a test suite"))
    with held, pytest.raises(Busy, match=r"board a \(swd4\.0\) is in use by pid .*purpose a test suite") as e:
        boards.leased(bench.bench, board, holder_info(purpose="edeploy test")).__enter__()
    assert e.value.exit_status == 75


def test_waiting_for_a_board(bench: FakeBench) -> None:
    bench.probe("swd4", "SER4")
    board = bench.board("a", CHIP, at=("swd4", 0), spec=SPEC)
    other = bench.bench.lease_board("a", holder_info(purpose="a test suite"))
    waited: list[str] = []

    def release_later() -> None:
        time.sleep(0.3)
        other.release()

    threading.Thread(target=release_later, daemon=True).start()
    with boards.leased(bench.bench, board, holder_info(), wait=True, on_wait=lambda what, _: waited.append(what)):
        pass
    assert waited
