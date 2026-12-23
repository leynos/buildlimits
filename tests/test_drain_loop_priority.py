"""The control loop's fault lines are written at error priority."""

import pytest
from priority_capture import capture_lines

from buildlimits import drain_loop
from buildlimits.drain_loop import MAX_INTERNAL_FAILURES, DrainLoop
from buildlimits.journal_priority import Priority


def _ignore_health(_reason: str) -> None:
    """Accept the health failure the loop reports."""


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Priority]]:
    """Collect each line the loop writes with its priority."""
    return capture_lines(monkeypatch, drain_loop)


def test_the_first_internal_error_is_an_error(
    written: list[tuple[str, Priority]],
) -> None:
    """The first fault is journalled once, at error priority."""
    loop = DrainLoop(sleep=lambda _seconds: None)
    loop._failure(RuntimeError("boom"), _ignore_health)
    loop._failure(RuntimeError("boom"), _ignore_health)
    assert [priority for _, priority in written] == [Priority.ERR], written
    assert written[0][0].startswith("internal error; draining before exit"), written


def test_the_operator_action_line_is_an_error(
    written: list[tuple[str, Priority]],
) -> None:
    """Persistent faults ask for an operator, once, at error priority."""
    loop = DrainLoop(sleep=lambda _seconds: None)
    for _ in range(MAX_INTERNAL_FAILURES + 2):
        loop._failure(RuntimeError("boom"), _ignore_health)
    action = [line for line in written if line[0].startswith("drain requires")]
    assert [priority for _, priority in action] == [Priority.ERR], written
