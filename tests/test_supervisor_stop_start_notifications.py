"""Stop-start waiter failures must not break graceful draining."""

import typing as typ

from test_supervisor_stop_report import world as world

from buildlimits import supervisor_shutdown
from buildlimits.journal_priority import Priority

if typ.TYPE_CHECKING:
    import pytest
    import test_supervisor_stop_report as reports


def test_ordinary_waiter_failures_are_recorded_and_later_waiters_are_attempted(
    world: reports.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop-start send errors stay bounded while graceful ownership remains."""
    disconnected, broken = 73, 74
    survivors = [75, 76]
    world.supervisor.admission.queue.extend((disconnected, broken, *survivors))
    received: list[int] = []

    def notify(request_id: int, _reply: object) -> None:
        """Model two broken send paths and independent later waiters."""
        if request_id == disconnected:
            world.supervisor.requests.failed_replies.add(request_id)
            raise OSError("private transport detail")
        if request_id == broken:
            raise KeyError("private notification detail")
        received.append(request_id)

    monkeypatch.setattr(world.supervisor.requests, "notify", notify)
    monkeypatch.setattr(supervisor_shutdown, "log", world.write_log)

    supervisor_shutdown.graceful_stop(world.supervisor)

    assert received == survivors, "later waiters are still notified in queue order"
    assert world.supervisor.admission.closing, "the graceful stop still begins"
    assert not world.groups.terminated, "notification failures kill no group"
    assert world.supervisor.exit_status is None, "the supervisor keeps draining"
    failure_fields = world.event_fields("stop_progress_failed")
    assert len(failure_fields) == 2, "one record per exception class"
    for failure in failure_fields:
        assert failure["stop_progress_reason"] == "notify", "identify the operation"
        assert failure["stop_progress_failure_count"] == 1, "count each failure once"
    assert world.lines_at(Priority.WARNING) == [
        "stop report notify failed (OSError)",
        "stop report notify failed (KeyError)",
    ], "failure details are reduced to their exception classes"
    assert "private" not in str(world.lines + world.events), (
        "exception messages are not retained"
    )

    world.supervisor._failed_replies()
    assert not world.supervisor.requests.failed_replies, (
        "the normal failed-reply cleanup remains available"
    )


def test_keyerror_in_graceful_announcement_preserves_group_ownership(
    world: reports.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ordinary announcement failure cannot turn a graceful stop unhealthy."""
    lines: list[tuple[Priority, str]] = []

    def write_log(
        message: str, *, priority: Priority = Priority.INFO, **_: object
    ) -> None:
        """Break only the initial line and retain its bounded diagnostic."""
        if message.startswith("stopping:"):
            raise KeyError("private journal detail")
        lines.append((priority, message))

    monkeypatch.setattr(supervisor_shutdown, "log", write_log)

    supervisor_shutdown.graceful_stop(world.supervisor)

    assert world.supervisor.admission.closing, "the graceful stop still begins"
    assert not world.groups.terminated, "announcement failure kills no group"
    assert world.supervisor.exit_status is None, "the supervisor keeps draining"
    assert lines == [(Priority.WARNING, "stop report publish failed (KeyError)")], (
        "the diagnostic records only the operation and exception class"
    )
    assert world.event_fields("stop_progress_failed"), (
        "the bounded failure metric is recorded"
    )
    assert "private" not in str(lines + world.events), (
        "exception details do not reach diagnostics"
    )
