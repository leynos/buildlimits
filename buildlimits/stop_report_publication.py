"""Write stop reports to independent journal and metric sinks.

The command unit supplies both writers. Each sink is attempted independently;
its bounded failure result lets the command record a diagnostic without
embedding exception messages or request identifiers.
"""

import contextlib
import dataclasses as dc
import functools as ft
import typing as typ

from buildlimits import stop_report_policy
from buildlimits.journal_priority import Priority, metric_priority
from buildlimits.metrics import gauge_fields
from buildlimits.metrics_schema import MAX_COUNTER
from buildlimits.stop_watch import StopStage

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from types import TracebackType

    from buildlimits.admission_state import Counts


@dc.dataclass(slots=True)
class FailureBoundary:
    """Capture ordinary exceptions while leaving process-level interrupts up.

    The boundary retains only the exception class. Its message may contain
    request, group or filesystem details that must not reach diagnostics.
    """

    error_type: type[Exception] | None = None

    def __enter__(self) -> FailureBoundary:
        """Return this capture for one operation.

        Returns
        -------
        FailureBoundary
            This empty capture.
        """
        return self

    def __exit__(
        self,
        _exception_type: type[BaseException] | None,
        error: BaseException | None,
        _traceback: TracebackType | None,
    ) -> bool:
        """Capture ``Exception`` subclasses but propagate other base errors.

        Returns
        -------
        bool
            True for an ordinary exception captured here; false otherwise.
        """
        if isinstance(error, Exception):
            self.error_type = type(error)
            return True
        return False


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
    """Use the journal even when the metric writer could not be bound."""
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
    """Record an identifier-free stop-report failure to independent sinks."""
    record_journal_failure(sinks.journal_writer, reason, error_type)
    with contextlib.suppress(Exception):
        fields = {} if sinks.counts is None else gauge_fields(sinks.counts())
        sinks.metric(
            "stop_progress_failed",
            **fields,
            stop_progress_reason=reason,
            stop_progress_failure_count=min(count, MAX_COUNTER),
        )


def render_and_publish(
    counts: cabc.Callable[[], Counts],
    sinks: ReportSinks,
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
        record_failure(sinks, "render", boundary.error_type)
        return

    publication_failures: tuple[type[Exception], ...] = ()
    boundary = FailureBoundary()
    with boundary:
        publication_failures = publish(
            RenderedReport(stage, seconds, line),
            sinks.journal_writer,
            ft.partial(sinks.metric, **gauge_fields(snapshot)),
        )
    if boundary.error_type is not None:
        record_failure(sinks, "publish", boundary.error_type)
    else:
        for error_type in publication_failures:
            record_failure(sinks, "publish", error_type)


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
    """Publish the initial stop announcement and contain a failed writer."""
    boundary = FailureBoundary()
    with boundary:
        sinks.journal_writer(message)
    if boundary.error_type is not None:
        record_failure(sinks, "publish", boundary.error_type)
