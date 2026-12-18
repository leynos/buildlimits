"""Capture the priority of each line a module writes to the journal."""

import typing as typ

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
        message: str, *, priority: Priority = Priority.INFO, **_kwargs: object
    ) -> None:
        """Keep one line with its priority."""
        lines.append((message, priority))

    for module in modules:
        monkeypatch.setattr(module, "log", record)
    return lines
