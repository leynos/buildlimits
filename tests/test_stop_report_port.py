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
        "stop_progress", stop_stage="slow", stop_seconds=10.0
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


@pytest.mark.parametrize("binding_fails", [False, True])
@pytest.mark.parametrize("accounting_fails", [False, True])
def test_progress_fault_is_recorded_without_masking_accounting(
    report_world: reports.World,
    monkeypatch: pytest.MonkeyPatch,
    *,
    accounting_fails: bool,
    binding_fails: bool,
) -> None:
    """A reporting fault preserves running work and any accounting exception."""
    world = report_world
    group = world.supervisor.admission.groups["g1"]
    fault = mock.Mock(side_effect=ValueError("private"))
    if binding_fails:
        monkeypatch.setattr(stop_report_wiring, "report_sinks", fault)
    else:
        monkeypatch.setattr(supervisor_stop_report, "report_due", fault)
    if accounting_fails:
        accounting = OSError("accounting")
        monkeypatch.setattr(
            world.supervisor, "_advance_tick", mock.Mock(side_effect=accounting)
        )
        with pytest.raises(OSError, match="accounting") as raised:
            world.tick_at(reports.DRAIN)
        assert raised.value is accounting, "the loop needs its original failure"
    else:
        world.tick_at(reports.DRAIN)
    assert world.supervisor.admission.groups["g1"] is group, "retain the same group"
    assert not world.groups.terminated, "a report cannot cancel a compiler"
    assert world.supervisor.exit_status is None, "the service is still draining"
    assert world.lines_at(Priority.WARNING) == [
        "stop report publish failed (ValueError)"
    ], "bound the diagnostic"
    failures = world.event_fields("stop_progress_failed")
    if binding_fails:
        assert not failures, "only the journal is available before binding"
        return
    assert len(failures) == 1, "record one failure"
    assert failures[0]["stop_progress_reason"] == "publish", "use the bounded reason"
