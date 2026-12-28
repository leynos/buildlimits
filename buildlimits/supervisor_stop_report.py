"""Claim the stop schedule and dispatch each due report.

The supervisor binds a watch, clock, counts reader, queue and notifier for
one event-loop turn. The publication adapter owns rendering, writer errors
and bounded diagnostics. The requester adapter broadcasts the claimed stage.
"""

import collections.abc as cabc
import dataclasses as dc
import typing as typ

from buildlimits import stop_report_publication, supervisor_requests
from buildlimits.stop_watch import StopBounds, StopStage, StopWatch

if typ.TYPE_CHECKING:
    from buildlimits.admission_state import Counts
    from buildlimits.config import SupervisorConfig
    from buildlimits.replies import Queued
    from buildlimits.stop_report_publication import ReportSinks

type _ReportClaim = cabc.Callable[[StopWatch, float], tuple[StopStage, float] | None]


@dc.dataclass(frozen=True, slots=True)
class ReportPort:
    """Live stop observations and a single queued-reply operation."""

    watch: StopWatch
    clock: cabc.Callable[[], float]
    counts: cabc.Callable[[], Counts]
    queue: cabc.Iterable[int]
    notify: cabc.Callable[[int, Queued], None]


def new_watch(settings: SupervisorConfig) -> StopWatch:
    """Build the stop watch whose stages follow the configured drain timeout.

    Returns
    -------
    StopWatch
        A watch that has not begun.
    """
    return StopWatch(StopBounds.from_drain_timeout(settings.drain_timeout_seconds))


def claim_due_report(watch: StopWatch, now: float) -> tuple[StopStage, float] | None:
    """Claim the due stage and measure it at the same clock instant.

    Returns
    -------
    tuple[StopStage, float] | None
        Stage and elapsed seconds, or no report on a quiet tick.
    """
    stage = watch.claim_due_stage(now)
    if stage is None:
        return None
    seconds = watch.elapsed(now)
    return None if seconds is None else (stage, seconds)


def report_due(
    port: ReportPort,
    sinks: ReportSinks,
    *,
    claim: _ReportClaim = claim_due_report,
) -> None:
    """Claim and publish one due stop report through explicit sink ports.

    Ordinary faults in each step are recorded independently, so a failed
    publication cannot suppress the queue update.
    """
    due = _claim_due(port, sinks, claim)
    if due is None:
        return
    stage, seconds = due
    stop_report_publication.render_and_publish(port.counts, sinks, stage, seconds)
    supervisor_requests.notify_stage(port, sinks, stage)


def _claim_due(
    port: ReportPort, sinks: ReportSinks, claim: _ReportClaim
) -> tuple[StopStage, float] | None:
    """Claim a stage while containing clock and schedule faults.

    Returns
    -------
    tuple[StopStage, float] | None
        The due stage and elapsed duration, or no report after a quiet tick
        or a contained fault.
    """
    boundary = stop_report_publication.FailureBoundary()
    due = None
    with boundary:
        due = claim(port.watch, port.clock())
    if boundary.error_type is not None:
        stop_report_publication.record_failure(sinks, "claim", boundary.error_type)
        return None
    return due
