"""A stop happens even when its clock or its diagnostic stream fails."""

import typing as typ

import pytest
from graceful_stop_helpers import build_running

from buildlimits import supervisor_shutdown

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.supervisor import Supervisor


@pytest.fixture
def supervisor(tmp_path: Path) -> cabc.Iterator[Supervisor]:
    """Build a supervisor with one running group."""
    built, _groups = build_running(tmp_path, lambda: 0.0)
    yield built
    built.selector.close()


def test_an_immediate_stop_survives_a_failed_announcement(
    supervisor: Supervisor,
) -> None:
    """The diagnostic stream cannot keep an immediate stop from draining."""

    def refuse(message: str, **_fields: object) -> None:
        """Fail the announcement as a closed stream does."""
        if message.startswith("stopping:"):
            raise OSError(32, "Broken pipe")

    supervisor_shutdown.stop(supervisor, refuse)
    assert not supervisor.admission.healthy, "admission still stops"


def test_a_failed_clock_read_does_not_abort_a_graceful_stop(
    supervisor: Supervisor,
) -> None:
    """Without a start time the stop goes unreported but still happens."""
    lines: list[str] = []

    def broken() -> float:
        """Fail as an injected clock might."""
        raise RuntimeError

    supervisor.clock = broken
    supervisor_shutdown.graceful_stop(
        supervisor, lambda message, **_fields: lines.append(message)
    )
    assert supervisor.admission.closing, "admission closes"
    assert "stop report claim failed (RuntimeError)" in lines, "and is recorded"
