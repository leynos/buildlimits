"""Claim the stop schedule and dispatch each due report.

The supervisor binds a watch, clock, counts reader, queue and notifier for
one event-loop turn. This unit renders and broadcasts the claimed stage
and records failures. The publication adapter owns independent sink writes.
"""

import collections.abc as cabc
import dataclasses as dc
import functools as ft
import typing as typ

from buildlimits import (
    stop_report_policy,
    stop_report_publication,
    stop_report_transport,
)
from buildlimits.failure_boundary import FailureBoundary
from buildlimits.metrics import gauge_fields
from buildlimits.stop_watch import StopBounds, StopStage, StopWatch

if typ.TYPE_CHECKING:
    from buildlimits.admission_state import Counts
    from buildlimits.config import SupervisorConfig
    from buildlimits.replies import Queued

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
    sinks: stop_report_publication.ReportSinks,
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
    render_and_publish(port.counts, sinks, stage, seconds)
    notify_stage(port, sinks, stage)


def _claim_due(
    port: ReportPort, sinks: stop_report_publication.ReportSinks, claim: _ReportClaim
) -> tuple[StopStage, float] | None:
    """Claim a stage while containing clock and schedule faults.

    Returns
    -------
    tuple[StopStage, float] | None
        The due stage and elapsed duration, or no report after a quiet tick
        or a contained fault.
    """
    boundary = FailureBoundary()
    due = None
    with boundary:
        due = claim(port.watch, port.clock())
    if boundary.error_type is not None:
        stop_report_publication.record_failure(sinks, "claim", boundary.error_type)
        return None
    return due


def notify_stage(
    port: ReportPort, sinks: stop_report_publication.ReportSinks, stage: StopStage
) -> None:
    """Send the stage to every waiter, then record the collected failure classes."""
    failures: dict[type[Exception], int] = {}
    for error_type in stop_report_transport.notify_waiters(
        port.notify, port.queue, stage
    ):
        failures[error_type] = failures.get(error_type, 0) + 1
    for error_type, count in failures.items():
        stop_report_publication.record_failure(sinks, "notify", error_type, count=count)


def can_report(watch: StopWatch, exit_status: int | None) -> bool:
    """Check whether a begun stop still owns the service, e.g. before exit.

    Returns
    -------
    bool
        Whether reporting may attempt to claim a stage.
    """
    return exit_status is None and watch.started_at is not None


def publish_start(port: ReportPort, sinks: stop_report_publication.ReportSinks) -> None:
    """Publish the initial stage through an already bound port and sinks."""
    stage = port.watch.stage(port.clock())
    if stage is not None:
        notify_stage(port, sinks, stage)


def render_and_publish(
    counts: cabc.Callable[[], Counts],
    sinks: stop_report_publication.ReportSinks,
    stage: StopStage,
    seconds: float,
) -> None:
    """Render aggregate counts and report independent sink failures."""
    boundary = FailureBoundary()
    line = ""
    with boundary:
        snapshot = counts()
        line = stop_report_policy.waiting_line(stage, seconds, snapshot)
    if boundary.error_type is not None:
        stop_report_publication.record_failure(sinks, "render", boundary.error_type)
        return

    publication_failures: tuple[type[Exception], ...] = ()
    boundary = FailureBoundary()
    with boundary:
        publication_failures = stop_report_publication.publish(
            stop_report_publication.RenderedReport(stage, seconds, line),
            sinks.journal_writer,
            ft.partial(sinks.metric, **gauge_fields(snapshot)),
        )
    if boundary.error_type is not None:
        stop_report_publication.record_failure(sinks, "publish", boundary.error_type)
    else:
        for error_type in publication_failures:
            stop_report_publication.record_failure(sinks, "publish", error_type)
