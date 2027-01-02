"""Hold what summary mode counts between ``outcome_store`` and reading records.

A busy host would otherwise write a record for each clean store result and
quiet-point decision. :class:`PeriodSummary` keeps both until its minute is
due, or until a stop forces it out, and then writes an ``outcome_reading``
record of counters and one ``outcome_store`` record for each operation. What the
journal refuses stays for the next minute.

``supervisor_outcomes`` composes one and hands it to
:class:`~buildlimits.outcome_telemetry.OutcomeTelemetry`, which decides what to
count; this module only accumulates and paces.
"""

import typing as typ

from buildlimits.outcome_store_summary import StoreTally

if typ.TYPE_CHECKING:
    from buildlimits.metrics import MetricsPort

READING_SUMMARY_SECONDS = 60.0
"""Longest interval between aggregate ``outcome_reading`` summary events."""

_READING_COUNTERS = (
    "readings",
    "readings_skipped",
    "readings_failed",
    "child_samples_taken",
    "child_sample_failures",
    "selections",
    "selections_quiet",
)


class PeriodSummary:
    """The open interval's reading counters and clean store results.

    Attributes
    ----------
    stores : StoreTally
        Clean store results awaiting their summary.

    Examples
    --------
    ``summary.count("readings")`` then ``summary.flush(metrics, now, force=True)``
    writes one ``outcome_reading`` record.
    """

    def __init__(self) -> None:
        """Start an empty interval."""
        self.stores: StoreTally = StoreTally()
        self._pending: dict[str, int] = dict.fromkeys(_READING_COUNTERS, 0)
        self._next_summary_at: float | None = None

    def count(self, field: str, amount: int = 1) -> None:
        """Add to one of the reading counters."""
        self._pending[field] += amount

    def flush(self, metrics: MetricsPort, now: float, *, force: bool = False) -> None:
        """Write the interval's counts at most once a minute.

        Parameters
        ----------
        metrics : MetricsPort
            Where the records go.
        now : float
            The supervisor's monotonic clock.
        force : bool
            Write whatever is pending immediately, as shutdown requires.
        """
        if self._next_summary_at is None:
            self._next_summary_at = now + READING_SUMMARY_SECONDS
        counts = {name: value for name, value in self._pending.items() if value}
        if not counts and not self.stores:
            return
        if not force and now < self._next_summary_at:
            return
        # A refused summary keeps its counts for the next one.
        if counts and metrics.emit("outcome_reading", **counts) is not False:
            self._pending = dict.fromkeys(_READING_COUNTERS, 0)
        self.stores.publish(metrics)
        self._next_summary_at = now + READING_SUMMARY_SECONDS
