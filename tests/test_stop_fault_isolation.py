"""A stop happens even when its clock or its diagnostic stream fails."""

import types
import typing as typ
from unittest import mock

import pytest
from graceful_stop_helpers import build_running

from buildlimits import supervisor_shutdown

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from graceful_stop_helpers import RecordingGroups

    from buildlimits.metrics import Metrics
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
    journal = mock.Mock(side_effect=OSError(32, "Broken pipe"))
    supervisor_shutdown.stop(supervisor, journal)
    journal.assert_any_call("stopping: draining every compiler group before exit")
    assert not supervisor.admission.healthy, "admission still stops"
    groups = typ.cast("RecordingGroups", supervisor.groups)
    assert groups.terminated == ["g1"], "and the running group is still cancelled"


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


def test_a_clock_that_fails_once_is_counted_in_the_metrics(
    supervisor: Supervisor,
) -> None:
    """A later successful read does not hide the failed first one."""
    events: list[tuple[str, object]] = []
    supervisor.metrics = typ.cast(
        "Metrics",
        types.SimpleNamespace(
            emit=lambda event, **fields: (
                events.append((event, fields.get("stop_progress_reason"))) or True
            )
        ),
    )
    reads = iter([RuntimeError()])

    def flaky() -> float:
        """Fail the first read only."""
        for error in reads:
            raise error
        return 0.0

    supervisor.clock = flaky
    supervisor_shutdown.graceful_stop(supervisor, lambda _message, **_fields: None)
    assert ("stop_progress_failed", "claim") in events, "the fault is counted"
