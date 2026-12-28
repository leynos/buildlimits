"""Failure boundaries for staged supervisor stop reporting."""

from unittest import mock

import pytest
import test_supervisor_stop_report as reports
from test_supervisor_stop_report import world as world

from buildlimits import supervisor_stop_report
from buildlimits.journal_priority import Priority


@pytest.fixture
def report_world(world: reports.World) -> reports.World:
    """Start graceful shutdown with the existing supervisor fixture.

    Returns
    -------
    World
        The running supervisor after its first stop tick.
    """
    world.supervisor.request_graceful_stop()
    world.supervisor._tick()
    return world


@pytest.mark.parametrize(
    ("operation", "expected_reason"),
    [("render", "render"), ("publish", "publish")],
)
def test_report_failures_are_recorded_and_do_not_skip_waiter_notifications(
    report_world: reports.World,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    expected_reason: str,
) -> None:
    """Rendering and publication faults remain independent of queue delivery."""
    world = report_world
    world.supervisor.admission.queue.append(73)
    received: list[tuple[int, object]] = []
    monkeypatch.setattr(
        world.supervisor.requests,
        "notify",
        lambda request_id, reply: received.append((request_id, reply)),
    )
    failed = mock.Mock(side_effect=RuntimeError("private diagnostic detail"))
    monkeypatch.setattr(
        supervisor_stop_report,
        ("waiting_line" if operation == "render" else "publish"),
        failed,
    )

    world.tick_at(reports.DRAIN)

    assert received == [(73, mock.ANY)], "a report fault does not block the waiter"
    assert [
        (event, fields["stop_progress_reason"])
        for event, fields in world.events
        if event == "stop_progress_failed"
    ] == [("stop_progress_failed", expected_reason)], (
        "the failure category is bounded and visible"
    )
    assert world.events[-1][1]["stop_progress_failure_count"] == 1, (
        "one report operation failed"
    )
    assert world.lines == [
        (Priority.WARNING, f"stop report {expected_reason} failed (RuntimeError)")
    ], "diagnostics expose the operation and class only"
    assert "private diagnostic detail" not in str(world.lines + world.events), (
        "exception text is not retained"
    )


def test_claim_failure_is_reported_without_crashing_the_supervisor(
    report_world: reports.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken schedule claim becomes an isolated bounded diagnostic."""
    failed = mock.Mock(side_effect=RuntimeError("private claim detail"))
    monkeypatch.setattr(supervisor_stop_report, "claim_due_report", failed)

    report_world.tick_at(reports.DRAIN)

    failed.assert_called_once()
    assert [
        (event, fields)
        for event, fields in report_world.events
        if event == "stop_progress_failed"
    ] == [
        (
            "stop_progress_failed",
            {"stop_progress_reason": "claim", "stop_progress_failure_count": 1},
        )
    ], "claim faults are observable without free-form fields"
    assert report_world.lines == [
        (
            Priority.WARNING,
            "stop report claim failed (RuntimeError)",
        )
    ], "the log contains only operation and exception class"
    assert report_world.supervisor.exit_status is None, "report failure is isolated"


def test_unexpected_notify_oserrors_are_counted_and_later_waiters_are_reached(
    report_world: reports.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unexpected reply faults are visible while remaining waiters are tried."""
    world = report_world
    world.supervisor.admission.queue.extend([73, 74, 75])
    received: list[int] = []

    def notify(request_id: int, _reply: object) -> None:
        """Fail two sends and retain the independent third attempt."""
        if request_id != 75:
            raise OSError("private transport detail")
        received.append(request_id)

    monkeypatch.setattr(world.supervisor.requests, "notify", notify)
    world.tick_at(reports.DRAIN)

    assert received == [75], "one waiter fault does not stop later notifications"
    assert [
        (event, fields)
        for event, fields in world.events
        if event == "stop_progress_failed"
    ] == [
        (
            "stop_progress_failed",
            {"stop_progress_reason": "notify", "stop_progress_failure_count": 2},
        )
    ], "escaped reply faults are aggregated without identifiers"
    assert world.lines[-1] == (
        Priority.WARNING,
        "stop report notify failed (OSError)",
    ), "the diagnostic does not include transport details"
    assert "private transport detail" not in str(world.lines), (
        "the exception message stays private"
    )
