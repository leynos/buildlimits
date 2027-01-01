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
    _record_failure(bound_sinks, outputs, boundary.error_type)


def _record_failure(
    sinks: stop_report_publication.ReportSinks | None,
    outputs: OutputBinding,
    error_type: type[Exception] | None,
) -> None:
    """Record an ordinary reporting fault using the available safe outputs."""
    if error_type is None:
        return
    if sinks is None:
        stop_report_publication.record_journal_failure(
            outputs.journal, "publish", error_type
        )
    else:
        stop_report_publication.record_failure(sinks, "publish", error_type)


def record_claim_failure(outputs: OutputBinding, error_type: type[Exception]) -> None:
    """Record that the stop's start time could not be read.

    Parameters
    ----------
    outputs : OutputBinding
        The lazily bound sinks, with the journal as the fallback.
    error_type : type[Exception]
        The failure's class; its message is never written.
    """
    boundary = FailureBoundary()
    bound_sinks = None
    with boundary:
        bound_sinks = outputs.bind()
    if bound_sinks is None:
        stop_report_publication.record_journal_failure(
            outputs.journal, "claim", error_type
        )
    else:
        stop_report_publication.record_failure(bound_sinks, "claim", error_type)


def begin(
    port: cabc.Callable[[], supervisor_stop_report.ReportPort],
    outputs: OutputBinding,
    announcement: str | None = None,
) -> None:
    """Attempt initial reporting without interrupting shutdown control.

    For example, a broken port binding records a bounded diagnostic and leaves
    the caller free to close admission or terminate groups as requested.
    """
    boundary = FailureBoundary()
    bound_sinks = None
    with boundary:
        bound_sinks = outputs.bind()
        start(port(), bound_sinks, announcement)
    _record_failure(bound_sinks, outputs, boundary.error_type)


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
    """Publish initial observations after shutdown control starts the watch.

    For example, start(port, outputs) broadcasts the initial stage
    without an additional announcement.
    """
    sinks = outputs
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
