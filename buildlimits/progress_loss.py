"""Account for bounded compiler diagnostic loss without retaining messages.

ProgressWriter records fixed causes through LossRecorder. AdapterMetrics reads
a published immutable summary without acquiring the writer lock, even during
signal handling. Detailed counters are only for callers outside signal handlers.
"""

import dataclasses
import enum
import typing as typ
from threading import Lock

from buildlimits.metrics_schema import MAX_COUNTER


class LossCause(enum.Enum):
    """Bounded reasons why a progress line was not delivered."""

    NO_STREAM = enum.auto()
    PULSE_BUSY = enum.auto()
    NOTICE_QUEUE_FULL = enum.auto()
    OFFER_FAILURE = enum.auto()
    THREAD_START_FAILURE = enum.auto()
    WRITE_EXCEPTION = enum.auto()
    SHORT_WRITE = enum.auto()
    DIAGNOSTIC_BUDGET = enum.auto()
    RENDER_EXCEPTION = enum.auto()


@dataclasses.dataclass(frozen=True, slots=True)
class LossSummary:
    """One immutable, lock-free view of observed progress loss."""

    dropped: int
    dominant_cause: LossCause | None


class LossRecorder(typ.Protocol):
    """Record delivery failures and expose consistent bounded observations."""

    def record(self, cause: LossCause) -> None:
        """Account for one failed delivery."""

    @property
    def summary(self) -> LossSummary:
        """Publish the latest total and cause without waiting on a lock."""

    def snapshot(self) -> dict[LossCause, int]:
        """Copy the fixed counters outside the signal path."""


class LossLedger:
    """Count delivery failures without retaining unbounded error details."""

    def __init__(self) -> None:
        """Start with no observed delivery failures."""
        self._lock = Lock()
        self._counts = dict.fromkeys(LossCause, 0)
        self._summary = LossSummary(0, None)

    @property
    def summary(self) -> LossSummary:
        """The latest immutable view, available without waiting for the writer."""
        return self._summary

    def record(self, cause: LossCause) -> None:
        """Record one fixed category without retaining exception details."""
        with self._lock:
            total = min(MAX_COUNTER, self._summary.dropped + 1)
            self._counts[cause] = min(MAX_COUNTER, self._counts[cause] + 1)
            dominant = max(LossCause, key=self._counts.__getitem__)
            self._summary = LossSummary(
                total, dominant if self._counts[dominant] else None
            )

    def snapshot(self) -> dict[LossCause, int]:
        """Copy cause counts while keeping the signal-path total lock-free.

        Returns
        -------
        dict[LossCause, int]
            An independent copy of the fixed cause counters.
        """
        with self._lock:
            return self._counts.copy()
