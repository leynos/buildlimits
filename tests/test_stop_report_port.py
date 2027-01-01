"""Drive stop reporting through in-memory collaborators.

The report needs only a schedule, aggregate counts, queued positions and
writers. A second tick at the same instant must leave every sink quiet.
"""

from unittest import mock

import pytest
import test_supervisor_stop_report as reports
from test_supervisor_stop_report import world as world
from test_supervisor_stop_report_failures import report_world as report_world

from buildlimits import (
    effect_dispatch,
    stop_report_publication,
    stop_report_wiring,
    supervisor_stop_report,
)
from buildlimits.admission_state import snapshot
from buildlimits.effects import NotifyQueued
from buildlimits.journal_priority import Priority
from buildlimits.metrics import gauge_fields
from buildlimits.replies import Queued
from buildlimits.stop_watch import StopBounds, StopStage, StopWatch


def test_due_report_needs_only_in_memory_ports() -> None:
    """An isolated slow report reaches both writers and the ordered queue once."""
    watch = StopWatch(StopBounds.from_drain_timeout(10))
    watch.begin(0)
    journal, metric, notify = mock.Mock(), mock.Mock(), mock.Mock()
    waiting = (13, 9)
    port = supervisor_stop_report.ReportPort(
        watch=watch,
        clock=lambda: 10.0,
        counts=lambda: snapshot([], queued=2, capacity=3),
        queue=waiting,
        notify=notify,
    )
    sinks = stop_report_publication.ReportSinks(journal, metric)
    supervisor_stop_report.report_due(port, sinks)
    supervisor_stop_report.report_due(port, sinks)

    journal.assert_called_once_with(mock.ANY, priority=Priority.WARNING)
    assert "0 running" in journal.call_args.args[0], "render the supplied counts"
    metric.assert_called_once_with(
        "stop_progress",
        **gauge_fields(snapshot([], queued=2, capacity=3)),
        stop_stage="slow",
        stop_seconds=10.0,
    )
    assert notify.call_count == len(waiting), "notify every waiter exactly once"
    for position, request in enumerate(waiting):
        assert notify.call_args_list[position] == mock.call(
            request, Queued(position, "slow")
        ), "each waiter receives its position and the claimed stage"


def test_queue_update_reads_only_the_current_stage() -> None:
    """A queued effect must not claim the report or need its publication sinks."""
    supervisor = mock.Mock(spec_set=["requests", "clock", "stop_watch"])
    supervisor.clock.return_value = 120
    supervisor.stop_watch.stage.return_value = StopStage.SLOW
    handler = effect_dispatch.effect_handlers(supervisor)[NotifyQueued]
    handler(NotifyQueued(17, 3))
    supervisor.stop_watch.stage.assert_called_once_with(120)
    supervisor.stop_watch.claim_due_stage.assert_not_called()
    supervisor.requests.notify.assert_called_once_with(17, Queued(3, "slow"))


@pytest.mark.parametrize("accounting_fails", [False, True])
def test_progress_fault_is_recorded_without_masking_accounting(
    report_world: reports.World,
    *,
    accounting_fails: bool,
) -> None:
    """Injected accounting and writer failures preserve compiler ownership."""
    world = report_world
    group = world.supervisor.admission.groups["g1"]
    world.now[0] = reports.DRAIN
    accounting = OSError("accounting")

    def advance() -> None:
        """Model the accounting operation independently of the reporting unit."""
        if accounting_fails:
            raise accounting

    def journal(message: str, **fields: object) -> None:
        """Fail the progress line while recording its bounded diagnostic."""
        if message.startswith("stop slow:"):
            raise ValueError("private")
        world.write_log(message, **fields)

    def tick() -> None:
        """Run one accounting turn with the failing progress writer."""
        stop_report_wiring.tick(
            world.supervisor._report_port,
            stop_report_wiring.OutputBinding(
                lambda: stop_report_publication.ReportSinks(
                    journal, world.supervisor.metrics.emit
                ),
                journal,
            ),
            lambda: world.supervisor.exit_status,
            advance,
        )

    if accounting_fails:
        with pytest.raises(OSError, match="accounting") as raised:
            tick()
        assert raised.value is accounting, "retain the original accounting fault"
    else:
        tick()
    assert world.supervisor.admission.groups["g1"] is group, "retain group ownership"
    assert not world.groups.terminated, "reporting cannot cancel the compiler"
    assert world.supervisor.exit_status is None, "the service keeps draining"
    assert world.lines_at(Priority.WARNING) == [
        "stop report publish failed (ValueError)"
    ], "bound the writer failure diagnostic"


@pytest.mark.parametrize("seconds", [reports.DRAIN, 5 * reports.DRAIN])
def test_status_document_cannot_claim_a_due_report(
    report_world: reports.World, seconds: float
) -> None:
    """Reading either due stage preserves every field of the stop schedule."""
    import dataclasses as dc

    from buildlimits import status

    world = report_world
    world.now[0] = seconds
    before = dc.replace(world.supervisor.stop_watch)
    lines = list(world.lines)
    metrics = list(world.progress_records())
    document = status.describe(world.supervisor)
    expected = StopStage.SLOW if seconds == reports.DRAIN else StopStage.BLOCKED
    assert document["stop_stage"] == expected.value, "show the observed stage"
    assert world.supervisor.stop_watch == before, "leave the entire watch unchanged"
    assert world.lines == lines, "status writes no journal records"
    assert world.progress_records() == metrics, "status emits no metrics"


def test_progress_metric_uses_the_rendered_count_snapshot() -> None:
    """The line and metric describe the same single observation."""
    counts = mock.Mock(return_value=snapshot([], queued=2, capacity=3))
    journal, metric = mock.Mock(), mock.Mock()
    supervisor_stop_report.render_and_publish(
        counts,
        stop_report_publication.ReportSinks(journal, metric),
        StopStage.SLOW,
        10.0,
    )
    counts.assert_called_once_with()
    assert "0 running" in journal.call_args.args[0], "line uses the supplied snapshot"
    assert metric.call_args.kwargs["queued"] == 2, "metric uses that same snapshot"
