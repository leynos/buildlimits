"""Bind stop observations and reporting sinks at the supervisor boundary.

The supervisor supplies its accounting step, observation port and writers to tick.
Shutdown policy uses the same bindings when starting either stop mode.
"""

import typing as typ

from buildlimits import stop_report_publication, supervisor_stop_report

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _attempt_progress(
    port: supervisor_stop_report.ReportPort,
    sinks: stop_report_publication.ReportSinks,
    exit_status: cabc.Callable[[], int | None],
) -> None:
    """Publish progress while the stop still owns the service."""
    boundary = stop_report_publication.FailureBoundary()
    with boundary:
        if supervisor_stop_report.can_report(port.watch, exit_status()):
            supervisor_stop_report.report_due(port, sinks)
    if boundary.error_type is not None:
        stop_report_publication.record_failure(sinks, "publish", boundary.error_type)


def tick(
    port: supervisor_stop_report.ReportPort,
    sinks: stop_report_publication.ReportSinks,
    exit_status: cabc.Callable[[], int | None],
    advance: cabc.Callable[[], None],
) -> None:
    """Attempt progress after accounting, preserving its original exception.

    For example, an accounting OSError still propagates after a failed report.
    """
    try:
        advance()
    except Exception:
        _attempt_progress(port, sinks, exit_status)
        raise
    _attempt_progress(port, sinks, exit_status)


def start(
    port: supervisor_stop_report.ReportPort,
    journal: cabc.Callable[..., None],
    metric: cabc.Callable[..., bool],
    announcement: str | None = None,
) -> None:
    """Begin the watch and publish initial observations through supplied writers.

    For example, start(port, journal, metric) broadcasts the initial stage
    without an additional announcement.
    """
    sinks = stop_report_publication.ReportSinks(journal, metric, port.counts)
    port.watch.begin(port.clock())
    supervisor_stop_report.publish_start(port, sinks)
    if announcement is not None:
        stop_report_publication.announce(sinks, announcement)
