"""The exceptions edeploy's library raises for every failure it reports: `EdeployError`, and `Busy` for a board
someone else holds."""

from __future__ import annotations


class EdeployError(Exception):
    """A failure edeploy reports to a person: the message says what went wrong and, where it can, what to do.
    `exit_status` is what the command exits with."""

    exit_status = 1


class Busy(EdeployError):
    """The chosen board is leased by someone else. The command exits 75, as probectl does."""

    exit_status = 75
