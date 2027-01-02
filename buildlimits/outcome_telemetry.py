"""Publish recorder effects through the supervisor's bounded observations.

``supervisor_outcomes.OutcomeShell`` gives :class:`OutcomeTelemetry` what the
cache-outcome recorder decided and what the store writer finished. It turns them
into ``cache_outcome``, ``outcome_reading``, ``outcome_store`` and
``outcome_offers`` events and the statistics and quiet-point spans. The journal
policy says which successes are only counted; the counts and their pacing belong
to ``outcome_period_summary``.
"""

import typing as typ

from buildlimits.journal_success import EVERY_RECORD
from buildlimits.outcome_period_summary import (
    READING_SUMMARY_SECONDS as READING_SUMMARY_SECONDS,
)
from buildlimits.outcome_period_summary import PeriodSummary
from buildlimits.outcome_recorder_types import QueryFinished, QueryStarted
from buildlimits.outcome_store_summary import emit_result

if typ.TYPE_CHECKING:
    from buildlimits.journal_success import JournalPolicy
    from buildlimits.metrics import MetricsPort
    from buildlimits.outcome_ports import StoreResult
    from buildlimits.outcome_recorder_types import Outputs
    from buildlimits.tracing import JournalTracer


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
    """Turn recorder values and store results into records and spans.

    Values are mapped to the fixed metrics and tracing catalogues. The policy
    decides whether a store result or quiet-point decision is written now or
    counted in the ``summary``, which holds the counts and paces their records.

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
    policy : JournalPolicy
        Says which store results and quiet-point decisions are summarized.
    summary : PeriodSummary | None
        Where counts wait for their record; omitted, a new one is started.
    """

    def __init__(
        self,
        metrics: MetricsPort,
        tracer: JournalTracer | None = None,
        *,
        policy: JournalPolicy = EVERY_RECORD,
        summary: PeriodSummary | None = None,
    ) -> None:
        """Bind the observation ports and the open summary."""
        self._metrics = metrics
        self._tracer = tracer
        self._policy = policy
        self._summary = PeriodSummary() if summary is None else summary
        self._query_span: _QuerySpanPort | None = None
        self._last_label: tuple[str, str] | None = None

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
            self._summary.count("readings")
            self._summary.count("readings_failed", int(reason != "none"))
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
        self._summary.count("readings_skipped")
        self._transition("gate_reason", reason)

    def child_sample(self, *, failed: bool) -> None:
        """Accumulate one full-emit sampling success or failure."""
        field = "child_sample_failures" if failed else "child_samples_taken"
        self._summary.count(field)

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
        self._summary.flush(self._metrics, now, force=force)

    def store_result(self, result: StoreResult) -> None:
        """Publish one aggregated asynchronous writer result, or count it."""
        if self._policy.summarizes_store(
            result.reason, result.discarded, result.seconds
        ):
            self._summary.stores.add(result.operation, result.records, result.events)
            return
        is_slow = self._policy.is_slow(result.seconds)
        emit_result(self._metrics, result, is_slow=is_slow)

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
        """Count or trace one due quiet-point decision, without identifiers."""
        if self._policy.summarizes:
            self._summary.count("selections")
            self._summary.count("selections_quiet", int(is_quiet))
            return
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
