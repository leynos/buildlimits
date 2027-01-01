"""Write stop reports to independent journal and metric sinks.

The command unit supplies both writers. Each sink is attempted independently;
its bounded failure result lets the command record a diagnostic without
embedding exception messages or request identifiers.
"""

import contextlib
import dataclasses as dc
import typing as typ

from buildlimits.failure_boundary import FailureBoundary
from buildlimits.journal_priority import Priority, metric_priority
from buildlimits.metrics import gauge_fields
from buildlimits.metrics_schema import MAX_COUNTER
from buildlimits.stop_watch import StopStage

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission_state import Counts


class MetricRejectedError(RuntimeError):
    """The metric boundary explicitly rejected the progress record."""


@dc.dataclass(frozen=True, slots=True)
class RenderedReport:
    """The policy output ready for journal and metric publication."""

    stage: StopStage
    seconds: float
    line: str


def publish(
    report: RenderedReport,
    journal_writer: cabc.Callable[..., None],
    metric: cabc.Callable[..., bool],
) -> tuple[type[Exception], ...]:
    """Attempt independent sinks and return bounded exception classes.

    Parameters
    ----------
    report : RenderedReport
        The stage, elapsed seconds and journal line to publish.
    journal_writer : Callable[..., None]
        Writes the line at the stage's priority.
    metric : Callable[..., bool]
        Records ``stop_progress``; ``False`` counts as a failure.

    Returns
    -------
    tuple[type[Exception], ...]
        One failure class per rejected or failed sink, without exception text.
    """
    journal = FailureBoundary()
    with journal:
        journal_writer(report.line, priority=priority_for(report.stage))
    metric_boundary = FailureBoundary()
    with metric_boundary:
        accepted = metric(
            "stop_progress",
            stop_stage=report.stage.value,
            stop_seconds=report.seconds,
        )
        if accepted is False:
            metric_boundary.error_type = MetricRejectedError
    return tuple(
        boundary.error_type
        for boundary in (journal, metric_boundary)
        if boundary.error_type is not None
    )


type _FailureReason = typ.Literal["claim", "render", "publish", "notify"]


@dc.dataclass(frozen=True, slots=True)
class ReportSinks:
    """Journal and metric writers shared by report and failure records.

    Attributes
    ----------
    journal_writer : Callable[..., None]
        Journal boundary that accepts a message and priority.
    metric : Callable[..., bool]
        Return whether the metric sink accepted the observation.
    counts : Callable[[], Counts] | None
        Optional live gauge reader for failure records. Progress gauges use
        the same snapshot as the rendered line.
    """

    journal_writer: cabc.Callable[..., None]
    metric: cabc.Callable[..., bool]
    counts: cabc.Callable[[], Counts] | None = None


def record_journal_failure(
    journal: cabc.Callable[..., None],
    reason: _FailureReason,
    error_type: type[BaseException],
) -> None:
    """Use the journal even when the metric writer could not be bound.

    Parameters
    ----------
    journal : Callable[..., None]
        Writes the diagnostic; its own failure is suppressed.
    reason : {"claim", "render", "publish", "notify"}
        The stop-report operation that failed.
    error_type : type[BaseException]
        The failure's class; its message is never written.
    """
    with contextlib.suppress(Exception):
        journal(
            f"stop report {reason} failed ({error_type.__name__})",
            priority=Priority.WARNING,
        )


def record_failure(
    sinks: ReportSinks,
    reason: _FailureReason,
    error_type: type[BaseException],
    *,
    count: int = 1,
) -> None:
    """Record an identifier-free stop-report failure to independent sinks.

    Parameters
    ----------
    sinks : ReportSinks
        The journal and metric writers, each attempted separately.
    reason : {"claim", "render", "publish", "notify"}
        The stop-report operation that failed.
    error_type : type[BaseException]
        The failure's class; its message is never written.
    count : int
        How many failures this record stands for, capped at the counter limit.
    """
    record_journal_failure(sinks.journal_writer, reason, error_type)
    fields: dict[str, object] = {}
    # A failing gauge reader must not cost the failure its event.
    with contextlib.suppress(Exception):
        if sinks.counts is not None:
            fields = dict(gauge_fields(sinks.counts()))
    with contextlib.suppress(Exception):
        sinks.metric(
            "stop_progress_failed",
            **fields,
            stop_progress_reason=reason,
            stop_progress_failure_count=min(count, MAX_COUNTER),
        )


def priority_for(stage: StopStage) -> Priority:
    """Return the journal priority assigned to one report stage.

    Returns
    -------
    Priority
        The journal rule for the matching stop progress metric.

    Raises
    ------
    KeyError
        A draining stop has no report.

    Examples
    --------
    >>> priority_for(StopStage.SLOW).name
    'WARNING'
    """
    if stage is StopStage.DRAINING:
        raise KeyError(stage)
    return metric_priority("stop_progress", {"stop_stage": stage.value})


def announce(sinks: ReportSinks, message: str) -> None:
    """Publish the initial stop announcement and contain a failed writer.

    Parameters
    ----------
    sinks : ReportSinks
        The writers; a failed announcement is recorded through them.
    message : str
        The line that says the stop has begun.
    """
    boundary = FailureBoundary()
    with boundary:
        sinks.journal_writer(message)
    if boundary.error_type is not None:
        record_failure(sinks, "publish", boundary.error_type)
