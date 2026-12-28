"""Write stop reports to independent journal and metric sinks.

The command unit supplies both writers. Each sink is attempted independently;
its bounded failure result lets the command record a diagnostic without
embedding exception messages or request identifiers.
"""

import dataclasses as dc
import typing as typ

from buildlimits import stop_report_policy

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from types import TracebackType

    from buildlimits.stop_watch import StopStage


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
    metric: cabc.Callable[..., object],
) -> tuple[type[Exception], ...]:
    """Attempt independent sinks and return bounded exception classes.

    Returns
    -------
    tuple[type[Exception], ...]
        One failure class per rejected or failed sink, without exception text.
    """
    journal = FailureBoundary()
    with journal:
        journal_writer(
            report.line, priority=stop_report_policy.priority_for(report.stage)
        )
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
