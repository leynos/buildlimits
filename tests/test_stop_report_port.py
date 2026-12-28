"""Drive stop reporting through in-memory collaborators.

The report needs only a schedule, aggregate counts, queued positions and
writers. A second tick at the same instant must leave every sink quiet.
"""

from unittest import mock

from buildlimits import stop_report_publication, supervisor_stop_report
from buildlimits.admission_state import snapshot
from buildlimits.journal_priority import Priority
from buildlimits.replies import Queued
from buildlimits.stop_watch import StopBounds, StopWatch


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
