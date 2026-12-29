"""Bind stop observations and reporting sinks at the supervisor boundary.

The supervisor supplies accounting and lazy observation and output bindings.
Shutdown policy uses the same bindings when starting either stop mode.
"""

import dataclasses as dc
import typing as typ

from buildlimits import stop_report_publication, supervisor_stop_report
from buildlimits.failure_boundary import FailureBoundary

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.supervisor import Supervisor


@dc.dataclass(frozen=True, slots=True)
class OutputBinding:
    """Bind outputs lazily with a journal fallback if construction fails."""

    bind: cabc.Callable[[], stop_report_publication.ReportSinks]
    journal: cabc.Callable[..., None]


def _attempt_progress(
    port: cabc.Callable[[], supervisor_stop_report.ReportPort],
    outputs: OutputBinding,
    exit_status: cabc.Callable[[], int | None],
) -> None:
    """Publish progress while the stop still owns the service."""
    boundary = FailureBoundary()
    bound_sinks = None
    with boundary:
        bound_sinks = outputs.bind()
        bound = port()
        if supervisor_stop_report.can_report(bound.watch, exit_status()):
            supervisor_stop_report.report_due(bound, bound_sinks)
    if boundary.error_type is not None:
        if bound_sinks is None:
            stop_report_publication.record_journal_failure(
                outputs.journal, "publish", boundary.error_type
            )
        else:
            stop_report_publication.record_failure(
                bound_sinks, "publish", boundary.error_type
            )


def tick(
    port: cabc.Callable[[], supervisor_stop_report.ReportPort],
    outputs: OutputBinding,
    exit_status: cabc.Callable[[], int | None],
    advance: cabc.Callable[[], None],
) -> None:
    """Attempt progress after accounting, preserving its original exception.

    For example, an accounting OSError still propagates after a failed report.
    """
    try:
        advance()
    except Exception:
        _attempt_progress(port, outputs, exit_status)
        raise
    _attempt_progress(port, outputs, exit_status)


def start(
    port: supervisor_stop_report.ReportPort,
    outputs: stop_report_publication.ReportSinks,
    announcement: str | None = None,
) -> None:
    """Begin the watch and publish initial observations through supplied writers.

    For example, start(port, outputs) broadcasts the initial stage
    without an additional announcement.
    """
    sinks = outputs
    port.watch.begin(port.clock())
    supervisor_stop_report.publish_start(port, sinks)
    if announcement is not None:
        stop_report_publication.announce(sinks, announcement)


def report_port(supervisor: Supervisor) -> supervisor_stop_report.ReportPort:
    """Compose live report inputs, e.g. after queue replacement on a later tick.

    Returns
    -------
    supervisor_stop_report.ReportPort
        The watch, observation readers and notification transport for this turn.
    """
    return supervisor_stop_report.ReportPort(
        supervisor.stop_watch,
        supervisor.clock,
        supervisor.admission.counts,
        supervisor.admission.queue,
        supervisor.requests.notify,
    )


def sinks(
    supervisor: Supervisor, journal: cabc.Callable[..., None]
) -> stop_report_publication.ReportSinks:
    """Bind the shared reporting outputs and their live gauge reader.

    Returns
    -------
    ReportSinks
        Writers for start-up, progress and bounded diagnostics.
    """
    return stop_report_publication.ReportSinks(
        journal, supervisor.metrics.emit, supervisor.admission.counts
    )
