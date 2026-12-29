"""Capture the priority of each line a module writes to the journal."""

import typing as typ

from buildlimits import cache_recovery, recovery_reporting
from buildlimits.journal_priority import Priority

if typ.TYPE_CHECKING:
    import types

    import pytest


def capture_lines(
    monkeypatch: pytest.MonkeyPatch, *modules: types.ModuleType
) -> list[tuple[str, Priority]]:
    """Replace each module's ``log`` and collect each line with its priority.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Fixture used to replace the module's writer.
    *modules : types.ModuleType
        The modules whose ``log`` name is replaced; they share one list.

    Returns
    -------
    list[tuple[str, Priority]]
        Each line written from now on, in order, with its priority.
    """
    lines: list[tuple[str, Priority]] = []

    def record(
        message: str,
        *,
        stream: typ.TextIO | None = None,
        priority: Priority = Priority.INFO,
    ) -> None:
        """Keep one line with its priority, wherever it was to be written."""
        del stream
        lines.append((message, priority))

    for module in modules:
        monkeypatch.setattr(module, "log", record)
    return lines


def capture_recovery(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Priority]]:
    """Collect every line the recovery machine and its guidance write.

    Returns
    -------
    list[tuple[str, Priority]]
        The list :func:`capture_lines` fills for the two modules.
    """
    return capture_lines(monkeypatch, cache_recovery, recovery_reporting)


def lines_at(lines: list[tuple[str, Priority]], name: str) -> list[str]:
    """Pick the captured lines written at one priority.

    Parameters
    ----------
    lines : list[tuple[str, Priority]]
        What :func:`capture_lines` collected.
    name : str
        The :class:`Priority` member's name, such as ``"ERR"``.

    Returns
    -------
    list[str]
        The text of each matching line, in order.
    """
    return [text for text, priority in lines if priority is Priority[name]]
