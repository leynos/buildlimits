"""Reading telemetry is transition-only and its counters never double count.

The publish path is also a schema boundary: every field an outcome event
carries must survive validation, or the journal silently loses the evidence a
report reads back.
"""

import typing as typ

from outcome_shell_test_support import RecordingMetrics

from buildlimits.metrics import Metrics
from buildlimits.outcome_recorder_types import OutcomeEvent, Outputs
from buildlimits.outcome_telemetry import READING_SUMMARY_SECONDS, OutcomeTelemetry

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion

    from buildlimits.outcome_vocabulary import OutcomeReason, RecordOmission


def _reading(*reasons: OutcomeReason) -> Outputs:
    """Build recorder outputs that carry only completed reading reasons."""
    return Outputs(reading_reasons=reasons)


def _published(*, omission: RecordOmission) -> Outputs:
    """Build recorder outputs carrying one published cached outcome.

    Returns
    -------
    Outputs
        One outcome event stating why its row was or was not stored.
    """
    return Outputs(
        events=(
            OutcomeEvent(
                cache_result="hit",
                outcome_attribution="solo",
                crate_origin="registry",
                outcome_reason="none",
                runtime_seconds=0.25,
                window_groups=1,
                child_sighting="seen",
                child_samples=1,
                record_omitted=omission,
            ),
        )
    )


def test_a_published_outcome_keeps_its_omission_reason_at_the_schema(
    metric_sink,
) -> None:
    """The reason an outcome became no store row survives validation.

    ``record_omitted`` carries a closed reason token, not a count. Classifying
    it as a counter dropped it from every ``cache_outcome`` event, so the
    observer could never name why a published outcome produced no store row.
    """
    metrics = Metrics(metric_sink)
    OutcomeTelemetry(metrics).publish(_published(omission="key_unavailable"))

    (record,) = metric_sink.records
    assert record["BUILD_LIMITS_EVENT"] == "cache_outcome", "the event is valid"
    assert record["BUILD_LIMITS_RECORD_OMITTED"] == "key_unavailable", (
        "the omission reason reaches the journal intact"
    )
    assert metrics.dropped_fields == 0, "no field of the event was refused"


def test_an_unknown_omission_reason_is_refused_by_the_schema(metric_sink) -> None:
    """A reason outside the closed vocabulary never reaches the journal."""
    metrics = Metrics(metric_sink)

    accepted = metrics.emit("cache_outcome", record_omitted="made_up")

    assert accepted, "the event itself remains valid"
    (record,) = metric_sink.records
    assert "BUILD_LIMITS_RECORD_OMITTED" not in record, "the unknown token is dropped"
    assert metrics.dropped_fields == 1, "and the loss is counted, not hidden"


def _reading_events(metrics: RecordingMetrics) -> list[dict[str, object]]:
    """Return the outcome_reading field mappings in emit order."""
    return [fields for event, fields in metrics.events if event == "outcome_reading"]


def _total(metrics: RecordingMetrics, name: str) -> int:
    """Sum one counter across every emitted outcome_reading event.

    Returns
    -------
    int
        The counter total, treating an omitted value as zero.
    """
    return sum(
        typ.cast("int", fields.get(name, 0)) for fields in _reading_events(metrics)
    )


def test_repeated_failures_cost_one_transition_and_one_summary() -> None:
    """A failing loop held for one minute writes two events, not sixty."""
    metrics = RecordingMetrics()
    telemetry = OutcomeTelemetry(metrics)

    for second in range(60):
        telemetry.publish(_reading("timeout"))
        telemetry.flush(float(second))
    telemetry.flush(READING_SUMMARY_SECONDS)

    assert _reading_events(metrics) == [
        {"outcome_reason": "timeout"},
        {"readings": 60, "readings_failed": 60},
    ], "an unchanged reason is reported once, then folded into the summary"
    assert _total(metrics, "readings") == 60, "the summary counts every reading"
    assert _total(metrics, "readings_failed") == 60, "every reading failed"


def test_reason_changes_are_transitions_and_totals_stay_exact(
    snapshot: SnapshotAssertion,
) -> None:
    """Transitions carry labels only, so totals are never counted twice."""
    metrics = RecordingMetrics()
    telemetry = OutcomeTelemetry(metrics)

    for reason in ("timeout", "timeout", "none", "none", "timeout"):
        telemetry.publish(_reading(reason))
    telemetry.reading_skipped("queued")
    telemetry.reading_skipped("queued")
    telemetry.child_sample(failed=False)
    telemetry.child_sample(failed=True)
    telemetry.flush(0.0)
    telemetry.flush(READING_SUMMARY_SECONDS)

    # The snapshot pins the emitted sequence: each changed state is reported
    # once, then the interval counters are summarized in one final event.
    assert _reading_events(metrics) == snapshot, (
        "the emitted transition and summary sequence changed"
    )
    assert _total(metrics, "readings") == 5, "five readings happened"
    assert _total(metrics, "readings_failed") == 3, "three of them failed"
    assert _total(metrics, "readings_skipped") == 2, "two gates skipped"
    assert _total(metrics, "child_samples_taken") == 1, "one sample succeeded"
    assert _total(metrics, "child_sample_failures") == 1, "one sample failed"


def test_forced_flush_emits_the_partial_interval_once() -> None:
    """Shutdown reports the remaining counts, and a second call is silent."""
    metrics = RecordingMetrics()
    telemetry = OutcomeTelemetry(metrics)
    telemetry.child_sample(failed=False)

    telemetry.flush(0.5, force=True)
    telemetry.flush(0.6, force=True)

    assert _reading_events(metrics) == [{"child_samples_taken": 1}], (
        "the forced summary is bounded to the pending interval"
    )


def test_idle_minutes_emit_no_summary() -> None:
    """A recorder with nothing pending does not write an empty event."""
    metrics = RecordingMetrics()
    telemetry = OutcomeTelemetry(metrics)

    for minute in range(3):
        telemetry.flush(float(minute) * READING_SUMMARY_SECONDS)

    assert _reading_events(metrics) == [], "no counters means no journal noise"


def test_the_offered_counts_emit_exact_values(metric_sink) -> None:
    """The offer metric carries counts, and only when one of them is non-zero.

    Three inputs pin the contract: an uncorrelated-only batch, a
    repeated-only batch, and a batch that offered neither. The last must be
    silent, so a healthy recorder publishes nothing.
    """
    telemetry = OutcomeTelemetry(Metrics(metric_sink))

    telemetry.offer(uncorrelated=1, repeated=0)
    telemetry.offer(uncorrelated=0, repeated=1)
    telemetry.offer(uncorrelated=0, repeated=0)

    offers = [
        record
        for record in metric_sink.records
        if record["BUILD_LIMITS_EVENT"] == "outcome_offers"
    ]
    assert len(offers) == 2, "the both-zero offer emits nothing"
    assert offers[0]["BUILD_LIMITS_OFFERED_UNCORRELATED_ROWS"] == "1", (
        "the uncorrelated-only offer states its count"
    )
    assert offers[0]["BUILD_LIMITS_OFFERED_REPEATED_ATTEMPTS"] == "0", (
        "and a zero repeat count"
    )
    assert offers[1]["BUILD_LIMITS_OFFERED_UNCORRELATED_ROWS"] == "0", (
        "the repeated-only offer states a zero uncorrelated count"
    )
    assert offers[1]["BUILD_LIMITS_OFFERED_REPEATED_ATTEMPTS"] == "1", (
        "and its repeat count"
    )
