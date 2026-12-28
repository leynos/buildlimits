"""Orchestrate one due stop report across explicit application ports.

The :mod:`buildlimits.stop_watch` owns stage scheduling. This command claims
that schedule, delegates wording to :mod:`buildlimits.stop_report_policy`,
delegates sink writes to :mod:`buildlimits.stop_report_publication`, and sends
queued replies through :mod:`buildlimits.supervisor_requests`. The supervisor
supplies journal and metric writers so this module does not reach into private
or transport-specific attributes.
"""

import collections.abc as cabc
import contextlib
import dataclasses as dc
import typing as typ

from buildlimits import (
    stop_report_policy,
    stop_report_publication,
    supervisor_requests,
)
from buildlimits.journal_priority import Priority
from buildlimits.metrics_schema import MAX_COUNTER
from buildlimits.stop_watch import StopBounds, StopStage, StopWatch

if typ.TYPE_CHECKING:
    from buildlimits.config import SupervisorConfig
    from buildlimits.supervisor import Supervisor

type _ReportClaim = cabc.Callable[[StopWatch, float], tuple[StopStage, float] | None]
type _FailureReason = typ.Literal["claim", "render", "publish", "notify"]


@dc.dataclass(frozen=True, slots=True)
class ReportSinks:
    """Journal and metric writers shared by report and failure records.

    Attributes
    ----------
    journal_writer : Callable[..., None]
        Journal boundary that accepts a message and priority.
    metric : Callable[..., object]
        Metric boundary for progress and bounded failure records.
    """

    journal_writer: cabc.Callable[..., None]
    metric: cabc.Callable[..., object]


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
    supervisor: Supervisor,
    sinks: ReportSinks,
    *,
    claim: _ReportClaim = claim_due_report,
) -> None:
    """Claim and publish one due stop report through explicit sink ports.

    The supervisor invokes this from its guarded ``finally`` boundary. Claim,
    rendering, publication and notification faults are recorded and contained
    here, so none can replace an accounting failure already unwinding.
    """
    due = _claim_due(supervisor, sinks, claim)
    if due is None:
        return
    stage, seconds = due
    _render_and_publish(supervisor, sinks, stage, seconds)
    notify_stage(supervisor, sinks, stage)


def notify_stage(supervisor: Supervisor, sinks: ReportSinks, stage: StopStage) -> None:
    """Notify the queue at stop start and on each due report.

    Defer diagnostics until all reachable waiters have had a turn. A fault
    traversing the queue must not discard earlier delivery failures.
    """
    failures: dict[type[Exception], int] = {}

    def remember_failure(error_type: type[Exception]) -> None:
        """Aggregate notification failures without retaining their text."""
        failures[error_type] = failures.get(error_type, 0) + 1

    boundary = stop_report_publication.FailureBoundary()
    with boundary:
        supervisor_requests.notify_waiters(
            supervisor.requests,
            supervisor.admission.queue,
            stage,
            on_failure=remember_failure,
        )
    if boundary.error_type is not None:
        remember_failure(boundary.error_type)
    for error_type, count in failures.items():
        record_failure(sinks, "notify", error_type, count=count)


def record_failure(
    sinks: ReportSinks,
    reason: _FailureReason,
    error_type: type[BaseException],
    *,
    count: int = 1,
) -> None:
    """Record an identifier-free stop-report failure to independent sinks."""
    with contextlib.suppress(Exception):
        sinks.journal_writer(
            f"stop report {reason} failed ({error_type.__name__})",
            priority=Priority.WARNING,
        )
    with contextlib.suppress(Exception):
        sinks.metric(
            "stop_progress_failed",
            stop_progress_reason=reason,
            stop_progress_failure_count=min(count, MAX_COUNTER),
        )


def _claim_due(
    supervisor: Supervisor, sinks: ReportSinks, claim: _ReportClaim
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
        due = claim(supervisor.stop_watch, supervisor.clock())
    if boundary.error_type is not None:
        record_failure(sinks, "claim", boundary.error_type)
        return None
    return due


def _render_and_publish(
    supervisor: Supervisor,
    sinks: ReportSinks,
    stage: StopStage,
    seconds: float,
) -> None:
    """Render aggregate counts and report independent sink failures."""
    boundary = stop_report_publication.FailureBoundary()
    line = ""
    with boundary:
        line = stop_report_policy.waiting_line(
            stage, seconds, supervisor.admission.counts()
        )
    if boundary.error_type is not None:
        record_failure(sinks, "render", boundary.error_type)
        return

    publication_failures: tuple[type[Exception], ...] = ()
    boundary = stop_report_publication.FailureBoundary()
    with boundary:
        publication_failures = stop_report_publication.publish(
            stop_report_publication.RenderedReport(stage, seconds, line),
            sinks.journal_writer,
            sinks.metric,
        )
    if boundary.error_type is not None:
        record_failure(sinks, "publish", boundary.error_type)
    else:
        for error_type in publication_failures:
            record_failure(sinks, "publish", error_type)
