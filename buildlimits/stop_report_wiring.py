"""Bind stop observations and reporting sinks at the supervisor boundary.

The supervisor supplies its accounting step and journal writer to tick.
Shutdown policy uses the same bindings when starting either stop mode.
"""

import typing as typ

from buildlimits import stop_report_publication, supervisor_stop_report

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.supervisor import Supervisor


def _attempt_progress(
    supervisor: Supervisor, journal: cabc.Callable[..., None]
) -> None:
    """Publish progress only while a stop still owns the service."""
    sinks = None
    boundary = stop_report_publication.FailureBoundary()
    with boundary:
        if (
            supervisor.exit_status is not None
            or supervisor.stop_watch.started_at is None
        ):
            return
        sinks = report_sinks(supervisor, journal)
        supervisor_stop_report.report_due(report_port(supervisor), sinks)
    if boundary.error_type is None:
        return
    if sinks is None:
        stop_report_publication.record_journal_failure(
            journal, "publish", boundary.error_type
        )
    else:
        stop_report_publication.record_failure(sinks, "publish", boundary.error_type)


def tick(
    supervisor: Supervisor,
    journal: cabc.Callable[..., None],
    advance: cabc.Callable[[], None],
) -> None:
    """Finish each accounting attempt with an independent progress attempt.

    Repeated accounting failures must not starve reports. On that path the
    drain loop must receive the original exception even if reporting fails.
    Process-level interrupts bypass ordinary failure handling.
    """
    try:
        advance()
    except Exception:
        _attempt_progress(supervisor, journal)
        raise
    _attempt_progress(supervisor, journal)


def report_port(supervisor: Supervisor) -> supervisor_stop_report.ReportPort:
    """Bind the live stop observations and waiter transport for one turn.

    Returns
    -------
    ReportPort
        Narrow collaborators shared by stop progress and queue updates.
    """
    return supervisor_stop_report.ReportPort(
        watch=supervisor.stop_watch,
        clock=supervisor.clock,
        counts=supervisor.admission.counts,
        queue=supervisor.admission.queue,
        notify=supervisor.requests.notify,
    )


def report_sinks(
    supervisor: Supervisor, journal: cabc.Callable[..., None]
) -> stop_report_publication.ReportSinks:
    """Inject journal and metric writers at the supervisor boundary.

    Returns
    -------
    stop_report_publication.ReportSinks
        Writers used for stop progress and bounded failure records.
    """
    return stop_report_publication.ReportSinks(
        journal_writer=journal, metric=supervisor.emit_metric
    )
