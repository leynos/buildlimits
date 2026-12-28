"""Failure boundaries for staged supervisor stop reporting."""

from unittest import mock

import pytest
import test_supervisor_stop_report as reports
from test_supervisor_stop_report import world as world

from buildlimits import supervisor_shutdown, supervisor_stop_report
from buildlimits.journal_priority import Priority


@pytest.fixture
def report_world(world: reports.World) -> reports.World:
    """Start graceful shutdown with the existing supervisor fixture.

    Returns
    -------
    World
        The running supervisor after its first stop tick.
    """
    reports._begin_stop(world)
    return world


def _sinks(
    world: reports.World,
    *,
    journal_writer=None,
    metric=None,
) -> supervisor_stop_report.ReportSinks:
    """Build explicit report sinks backed by the fixture's captured outputs."""
    if journal_writer is None:
        journal_writer = world.write_log
    if metric is None:
        metric = world.supervisor.metrics.emit
    return supervisor_stop_report.ReportSinks(journal_writer, metric)


def test_tick_reports_progress_and_notifies_waiters_together(
    report_world: reports.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One real tick writes the report and sends the same stage to waiters."""
    world = report_world
    world.supervisor.admission.queue.append(999)
    received = []
    monkeypatch.setattr(
        world.supervisor.requests,
        "notify",
        lambda request_id, reply: received.append((request_id, reply)),
    )
    world.tick_at(reports.DRAIN)

    from buildlimits.replies import Queued

    assert world.lines[-1] == (
        Priority.WARNING,
        reports._expected("slow", 120),
    ), "the tick writes the operator report"
    assert world.progress_records() == [("slow", reports.DRAIN)], (
        "the same tick publishes its structured report"
    )
    assert received == [(999, Queued(0, "slow"))], "the waiter sees the current stage"


@pytest.mark.parametrize("operation", ["render", "publish"])
def test_report_failures_are_recorded_and_do_not_skip_waiter_notifications(
    report_world: reports.World,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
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
    sinks = _sinks(world)
    if operation == "render":
        from buildlimits.admission import Admission

        monkeypatch.setattr(
            Admission,
            "counts",
            mock.Mock(side_effect=RuntimeError("private diagnostic detail")),
        )
        expected_reason = "render"
    else:
        sinks = supervisor_stop_report.ReportSinks(
            sinks.journal_writer,
            world.failing_metric(
                "stop_progress", RuntimeError("private diagnostic detail")
            ),
        )
        expected_reason = "publish"

    world.now[0] = reports.DRAIN
    supervisor_stop_report.report_due(world.supervisor, sinks)

    from buildlimits.replies import Queued

    assert received == [(73, Queued(0, "slow"))], "the waiter sees the due stage"
    failures = world.event_fields("stop_progress_failed")
    assert failures == [
        {
            "stop_progress_reason": expected_reason,
            "stop_progress_failure_count": 1,
        }
    ], "each failure uses the closed vocabulary and bounded count"
    assert world.lines[-1] == (
        Priority.WARNING,
        f"stop report {expected_reason} failed (RuntimeError)",
    ), "diagnostics expose the operation and class only"
    assert "private diagnostic detail" not in str(world.lines + world.events), (
        "exception text is not retained"
    )


def test_claim_failure_uses_the_explicit_injected_seam(
    report_world: reports.World,
) -> None:
    """A broken claim becomes an isolated bounded diagnostic."""
    world = report_world
    sinks = _sinks(world)
    world.now[0] = reports.DRAIN

    supervisor_stop_report.report_due(
        world.supervisor,
        sinks,
        claim=mock.Mock(side_effect=RuntimeError("private claim detail")),
    )

    assert world.event_fields("stop_progress_failed") == [
        {
            "stop_progress_reason": "claim",
            "stop_progress_failure_count": 1,
        }
    ], "claim faults are observable without free-form fields"
    assert world.lines[-1] == (
        Priority.WARNING,
        "stop report claim failed (RuntimeError)",
    ), "the log contains only operation and exception class"
    assert world.supervisor.exit_status is None, "report failure is isolated"


def _run_keyerror_case(
    world: reports.World,
    monkeypatch: pytest.MonkeyPatch,
    sinks: supervisor_stop_report.ReportSinks,
    operation: str,
) -> None:
    """Inject one ordinary exception at the selected report boundary."""
    from buildlimits.admission import Admission

    world.now[0] = reports.DRAIN
    match operation:
        case "claim":
            supervisor_stop_report.report_due(
                world.supervisor,
                sinks,
                claim=mock.Mock(side_effect=KeyError("private claim detail")),
            )
            return
        case "render":
            monkeypatch.setattr(
                Admission,
                "counts",
                mock.Mock(side_effect=KeyError("private render detail")),
            )
        case "publish":
            sinks = supervisor_stop_report.ReportSinks(
                sinks.journal_writer,
                world.failing_metric(
                    "stop_progress", KeyError("private publish detail")
                ),
            )
        case "notify":
            monkeypatch.setattr(
                world.supervisor.requests,
                "notify",
                mock.Mock(side_effect=KeyError("private notification detail")),
            )
        case _:
            raise AssertionError(f"unknown report operation: {operation}")
    supervisor_stop_report.report_due(world.supervisor, sinks)


@pytest.mark.parametrize("operation", ["claim", "render", "publish", "notify"])
def test_keyerror_at_each_report_boundary_is_contained(
    report_world: reports.World,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """Every ordinary report exception is contained and recorded by category."""
    from buildlimits.replies import Queued

    world = report_world
    sinks = _sinks(world)
    received: list[tuple[int, object]] = []
    world.supervisor.admission.queue.append(73)
    monkeypatch.setattr(
        world.supervisor.requests,
        "notify",
        lambda request_id, reply: received.append((request_id, reply)),
    )
    _run_keyerror_case(world, monkeypatch, sinks, operation)

    failure = world.event_fields("stop_progress_failed")[0]
    assert failure["stop_progress_reason"] == operation, (
        "the failure category is closed"
    )
    assert failure["stop_progress_failure_count"] == 1, "one failure is counted"
    assert world.lines[-1] == (
        Priority.WARNING,
        f"stop report {operation} failed (KeyError)",
    ), "only the static operation and exception class are logged"
    expected_replies = {
        "claim": [],
        "render": [(73, Queued(0, "slow"))],
        "publish": [(73, Queued(0, "slow"))],
        "notify": [],
    }
    assert received == expected_replies[operation], (
        "notification proceeds independently when the reporting stage permits it"
    )
    assert "private" not in str(world.lines + world.events), "details stay private"


def test_keyerror_in_failure_sinks_is_suppressed_but_keyboard_interrupt_propagates(
    report_world: reports.World,
) -> None:
    """Failure telemetry is isolated without swallowing BaseException."""
    world = report_world
    world.now[0] = reports.DRAIN
    broken_sink = mock.Mock(side_effect=KeyError("private sink detail"))
    broken_sinks = supervisor_stop_report.ReportSinks(broken_sink, broken_sink)
    claim = mock.Mock(side_effect=KeyError("private claim detail"))
    supervisor_stop_report.report_due(world.supervisor, broken_sinks, claim=claim)

    with pytest.raises(KeyboardInterrupt):
        supervisor_stop_report.report_due(
            world.supervisor,
            broken_sinks,
            claim=mock.Mock(side_effect=KeyboardInterrupt),
        )


def test_initial_waiter_failures_are_recorded_after_all_notifications(
    world: reports.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop-start notification boundary records its aggregate failures."""
    world.supervisor.admission.queue.extend([73, 74, 75])
    received: list[int] = []

    def notify(request_id: int, _reply: object) -> None:
        """Fail two writes but attempt the independent third waiter."""
        if request_id != 75:
            raise OSError("private transport detail")
        received.append(request_id)

    monkeypatch.setattr(world.supervisor.requests, "notify", notify)
    reports._begin_stop(world)

    assert received == [75], "later waiters remain reachable after send faults"
    failure = world.event_fields("stop_progress_failed")[0]
    assert failure["stop_progress_reason"] == "notify", "the operation is bounded"
    assert failure["stop_progress_failure_count"] == 2, "both sends are counted"


def test_journal_and_metric_oserrors_are_independently_reported(
    report_world: reports.World,
) -> None:
    """Either publication sink can fail without hiding the other failure."""
    world = report_world

    def fail_report_line(
        message: str, *, priority: Priority = Priority.INFO, **_: object
    ) -> None:
        """Fail the stop line but accept its later failure diagnostic."""
        if message.startswith("stop slow:"):
            raise OSError("private journal detail")
        world.lines.append((priority, message))

    world.now[0] = reports.DRAIN
    sinks = _sinks(
        world,
        journal_writer=fail_report_line,
        metric=world.failing_metric("stop_progress", OSError("private metric detail")),
    )
    supervisor_stop_report.report_due(world.supervisor, sinks)

    failures = world.event_fields("stop_progress_failed")
    expected = {"stop_progress_reason": "publish", "stop_progress_failure_count": 1}
    assert failures == [expected, expected], "both sinks report a bounded failure"
    warning = (Priority.WARNING, "stop report publish failed (OSError)")
    assert world.lines == [warning, warning], "neither log exposes the sink message"
    assert "private" not in str(world.lines + world.events), "details stay private"


def test_graceful_stop_log_failure_is_reported_without_changing_ownership(
    world: reports.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed initial stop line is visible while graceful ownership remains."""
    monkeypatch.setattr(
        supervisor_shutdown, "log", mock.Mock(side_effect=OSError("private log detail"))
    )
    reports._begin_stop(world, is_graceful=True)

    assert world.supervisor.admission.closing, "the graceful stop still begins"
    assert not world.groups.terminated, "the announcement failure kills no group"
    failure = world.event_fields("stop_progress_failed")[0]
    assert failure["stop_progress_reason"] == "publish", "the operation is bounded"
    assert failure["stop_progress_failure_count"] == 1, "the failure is counted"


@pytest.mark.parametrize("error_type", [KeyError, RuntimeError])
def test_ordinary_journal_failure_still_attempts_progress_metric(
    report_world: reports.World,
    error_type: type[Exception],
) -> None:
    """A broken journal encoder cannot suppress the independent metric sink."""
    world = report_world

    def write(message: str, *, priority: Priority = Priority.INFO) -> None:
        """Reject progress but retain the bounded failure diagnostic."""
        if message.startswith("stop slow:"):
            raise error_type("private journal detail")
        world.write_log(message, priority=priority)

    world.now[0] = reports.DRAIN
    supervisor_stop_report.report_due(
        world.supervisor, _sinks(world, journal_writer=write)
    )
    assert world.progress_records() == [("slow", reports.DRAIN)], "metric attempted"
    assert world.event_fields("stop_progress_failed") == [
        {"stop_progress_reason": "publish", "stop_progress_failure_count": 1}
    ], "publication failure remains bounded"
    assert "private" not in str(world.lines + world.events), "exception text omitted"


def test_rejected_progress_metric_reaches_the_failure_boundary(
    report_world: reports.World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A False metric result survives the supervisor forwarding boundary."""
    world = report_world
    original = world.supervisor.metrics.emit

    def emit(event: str, **fields: object) -> bool:
        """Reject the progress record while accepting the failure diagnostic."""
        return False if event == "stop_progress" else original(event, **fields)

    monkeypatch.setattr(world.supervisor.metrics, "emit", emit)
    world.tick_at(reports.DRAIN)
    assert reports._expected("slow", 120) in world.lines_at(Priority.WARNING), (
        "journal publication succeeds independently"
    )
    failures = world.event_fields("stop_progress_failed")
    assert len(failures) == 1, "one rejection crosses the real supervisor sink"
    assert failures[0]["stop_progress_reason"] == "publish", "bounded operation"
    assert failures[0]["stop_progress_failure_count"] == 1, "one rejected record"
    assert world.supervisor.admission.closing, "graceful ownership remains"
    assert not world.groups.terminated, "report rejection kills no groups"


def test_periodic_report_counts_mixed_failures_and_reaches_later_waiter(
    report_world: reports.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One slow tick preserves queue positions and counts each failure class."""
    from buildlimits.replies import Queued

    world = report_world
    errors = {73: OSError, 74: KeyError, 75: OSError}
    world.supervisor.admission.queue.extend([*errors, 76])
    received: list[tuple[int, Queued]] = []

    def notify(request_id: int, reply: Queued) -> None:
        """Reject the first three deliveries before accepting the last."""
        if request_id in errors:
            raise errors[request_id]("private")
        received.append((request_id, reply))

    monkeypatch.setattr(world.supervisor.requests, "notify", notify)
    world.tick_at(reports.DRAIN)

    assert received == [(76, Queued(3, "slow"))], "retain the original position"
    failures = world.event_fields("stop_progress_failed")
    assert [
        (fields["stop_progress_reason"], fields["stop_progress_failure_count"])
        for fields in failures
    ] == [("notify", 2), ("notify", 1)], "count each class in first-seen order"
    assert world.lines_at(Priority.WARNING)[-2:] == [
        "stop report notify failed (OSError)",
        "stop report notify failed (KeyError)",
    ], "journal only the exception classes"
