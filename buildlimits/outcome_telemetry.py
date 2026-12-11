"""Publish recorder effects through the supervisor's bounded observations."""

import typing as typ

from buildlimits.outcome_recorder_types import QueryFinished, QueryStarted

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.metrics import MetricsPort
    from buildlimits.outcome_recorder_types import Outputs
    from buildlimits.tracing import JournalTracer

READING_SUMMARY_SECONDS = 60.0
"""Longest interval between aggregate ``outcome_reading`` summary events."""

_READING_COUNTERS = (
    "readings",
    "readings_skipped",
    "readings_failed",
    "child_samples_taken",
    "child_sample_failures",
    "kache_events_unclaimed",
    "kache_events_malformed",
    "kache_log_resyncs",
    "kache_events_overflow",
    "kache_log_read_errors",
)

_EVIDENCE_FIELDS = {
    "unclaimed": "kache_events_unclaimed",
    "malformed": "kache_events_malformed",
    "resyncs": "kache_log_resyncs",
    "overflow": "kache_events_overflow",
    "read_errors": "kache_log_read_errors",
}
"""The event-log tail's cumulative counts and the summary field of each."""


class _QuerySpanPort(typ.Protocol):
    """The span operation needed to finish one statistics query."""

    def finish(
        self,
        *,
        outcome: str,
        failure_category: str = "none",
        stop_mode: str = "none",
        retry_attempt: int = 0,
    ) -> None:
        """Publish the query's fixed terminal classification."""


class OutcomeTelemetry:
    """Map recorder values to the fixed metrics and tracing catalogues.

    ``outcome_reading`` is deliberately not one event per decision. A reading
    failure retried every second would otherwise write roughly 86,400 events a
    day, which is the journal flooding D6 and R3 set out to prevent. Instead the
    event is emitted when the reading state changes, plus a bounded summary of
    the interval's counters, so a steady state costs one event a minute.

    Parameters
    ----------
    metrics : MetricsPort
        Failure-isolated supervisor event transport.
    tracer : JournalTracer | None
        Optional span producer.
    """

    def __init__(
        self, metrics: MetricsPort, tracer: JournalTracer | None = None
    ) -> None:
        """Bind the observation ports and start an empty reading interval."""
        self._metrics = metrics
        self._tracer = tracer
        self._query_span: _QuerySpanPort | None = None
        self._pending: dict[str, int] = dict.fromkeys(_READING_COUNTERS, 0)
        self._last_label: tuple[str, str] | None = None
        self._next_summary_at: float | None = None
        self._seen_evidence: dict[str, int] = {}

    def publish(self, outputs: Outputs) -> None:
        """Publish completed outcome events, reasons and query transitions."""
        for event in outputs.events:
            self._metrics.emit(
                "cache_outcome",
                cache_result=event.cache_result,
                outcome_attribution=event.outcome_attribution,
                crate_origin=event.crate_origin,
                outcome_reason=event.outcome_reason,
                runtime_seconds=event.runtime_seconds,
                window_groups=event.window_groups,
                child_sighting=event.child_sighting,
                child_samples=event.child_samples,
                # The outcome's own event states why it was not stored, so the
                # observer names a category a published outcome took rather
                # than leaving its absence unexplained.
                record_omitted=event.record_omitted,
            )
        for reason in outputs.reading_reasons:
            self._pending["readings"] += 1
            self._pending["readings_failed"] += int(reason != "none")
            self._transition("outcome_reason", reason)
        for transition in outputs.spans:
            match transition:
                case QueryStarted():
                    self._start_query(transition)
                case QueryFinished():
                    self._finish_query(transition)

    def reading_skipped(self, reason: str) -> None:
        """Count one gate skip and report a changed reading state.

        Examples
        --------
        A gate that stays closed reports its reason once, not once a tick.
        """
        self._pending["readings_skipped"] += 1
        self._transition("gate_reason", reason)

    def evidence(self, counts: cabc.Mapping[str, int]) -> None:
        """Add what the event-log tail counted since the last call.

        The tail's counts are cumulative; the summary event carries each
        interval's change so a report's totals add up without double counting.

        Examples
        --------
        Counts of 2 then 5 report 2 and then 3.
        """
        for name, field in _EVIDENCE_FIELDS.items():
            total = counts.get(name, 0)
            self._pending[field] += max(0, total - self._seen_evidence.get(name, 0))
            self._seen_evidence[name] = total

    def child_sample(self, *, failed: bool) -> None:
        """Accumulate one full-emit sampling success or failure."""
        field = "child_sample_failures" if failed else "child_samples_taken"
        self._pending[field] += 1

    def flush(self, now: float, *, force: bool = False) -> None:
        """Emit the interval's reading counters at most once a minute.

        Parameters
        ----------
        now : float
            The supervisor's monotonic clock.
        force : bool
            Emit whatever is pending immediately, as shutdown requires.

        Examples
        --------
        Forced at stop, the summary still carries the final partial interval.
        """
        if self._next_summary_at is None:
            self._next_summary_at = now + READING_SUMMARY_SECONDS
        counts = {name: value for name, value in self._pending.items() if value}
        if not counts:
            return
        if not force and now < self._next_summary_at:
            return
        self._metrics.emit("outcome_reading", **counts)
        self._pending = dict.fromkeys(_READING_COUNTERS, 0)
        self._next_summary_at = now + READING_SUMMARY_SECONDS

    def store_result(
        self, *, operation: str, reason: str, records: int, discarded: int
    ) -> None:
        """Publish one aggregated asynchronous writer result."""
        self._metrics.emit(
            "outcome_store",
            store_operation=operation,
            store_reason=reason,
            store_records=records,
            store_discarded=discarded,
        )

    def offer(self, *, uncorrelated: int, repeated: int) -> None:
        """Publish the correlation outcome of one published record batch.

        The labels are counts, never identities: no attempt, generation, path
        or cache key reaches the metric. A batch that offered neither an
        uncorrelated nor a repeated row emits nothing, so a healthy recorder
        stays quiet.
        """
        if not uncorrelated and not repeated:
            return
        self._metrics.emit(
            "outcome_offers",
            offered_uncorrelated_rows=uncorrelated,
            offered_repeated_attempts=repeated,
        )

    def selection(self, *, is_quiet: bool) -> None:
        """Trace one due quiet-point decision without adding identifiers."""
        if self._tracer is None:
            return
        span = self._tracer.start("admission_selection")
        if span is not None:
            span.finish(outcome="completed" if is_quiet else "cancelled")

    def _transition(self, field: str, reason: str) -> None:
        """Emit one reading state change, suppressing an unchanged one."""
        label = (field, reason)
        if label == self._last_label:
            return
        self._last_label = label
        self._metrics.emit("outcome_reading", **{field: reason})

    def _start_query(self, _transition: QueryStarted) -> None:
        """Open the one span that represents a live statistics query."""
        if self._tracer is not None:
            self._query_span = self._tracer.start("statistics_read")

    def _finish_query(self, transition: QueryFinished) -> None:
        """Close a query span after its reducer has chosen a bounded reason."""
        span, self._query_span = self._query_span, None
        if span is None:
            return
        reason = transition.reason
        span.finish(
            outcome="completed" if reason == "none" else "failed",
            failure_category="none" if reason == "none" else "statistics_query",
        )
