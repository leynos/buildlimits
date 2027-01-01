"""Capture ordinary failures without retaining sensitive exception messages.

Callers wrap one operation that must not stop the work around it, then read
``error_type`` to decide what to record::

    boundary = FailureBoundary()
    with boundary:
        write_report()
    if boundary.error_type is not None:
        record(boundary.error_type.__name__)

Stop reporting and shutdown use one boundary per operation, so a failed sink
or clock read never skips the next step.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    from types import TracebackType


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
