"""kache's event-log counters reach the journal, the report and the status line."""

import datetime as dt
import typing as typ

from outcome_shell_test_support import RecordingMetrics

from buildlimits import metrics_schema
from buildlimits.metrics_query import Window
from buildlimits.metrics_records import Record
from buildlimits.metrics_report import report
from buildlimits.outcome_telemetry import READING_SUMMARY_SECONDS, OutcomeTelemetry
from buildlimits.status_render_outcomes import outcome_lines

_FIELDS = {
    "unclaimed": "kache_events_unclaimed",
    "malformed": "kache_events_malformed",
    "resyncs": "kache_log_resyncs",
    "overflow": "kache_events_overflow",
    "read_errors": "kache_log_read_errors",
}


def test_the_tail_counters_are_schema_counters() -> None:
    """Every counter the tail keeps is a bounded schema counter."""
    assert set(_FIELDS.values()) <= metrics_schema.COUNTERS, (
        "Every counter the tail keeps is a bounded schema counter"
    )


def test_each_summary_carries_only_the_change_since_the_last() -> None:
    """Cumulative tail counts become per-interval deltas, so totals stay exact."""
    metrics = RecordingMetrics()
    telemetry = OutcomeTelemetry(metrics)
    counts = {"unclaimed": 2, "malformed": 0, "resyncs": 1}
    telemetry.record_evidence(counts)
    telemetry.flush(0.0)
    telemetry.flush(READING_SUMMARY_SECONDS)
    counts.update(unclaimed=5, resyncs=1)
    telemetry.record_evidence(counts)
    telemetry.flush(2 * READING_SUMMARY_SECONDS)
    first, second = (f for e, f in metrics.events if e == "outcome_reading")
    assert first == {"kache_events_unclaimed": 2, "kache_log_resyncs": 1}, (
        "Cumulative tail counts become per-interval deltas, so totals stay exact (check 1)"
    )
    assert second == {"kache_events_unclaimed": 3}, (
        "Cumulative tail counts become per-interval deltas, so totals stay exact (check 2)"
    )


def test_an_unchanged_tail_adds_no_summary() -> None:
    """A quiet log costs no journal events."""
    metrics = RecordingMetrics()
    telemetry = OutcomeTelemetry(metrics)
    telemetry.record_evidence({"unclaimed": 0})
    telemetry.flush(0.0, force=True)
    assert not metrics.events, "A quiet log costs no journal events"


def test_the_metrics_report_totals_the_tail_counters() -> None:
    """The report states how much of the log nobody claimed or could read."""
    moment = dt.datetime(2026, 12, 11, 12, tzinfo=dt.UTC)
    records = (
        Record(
            "supervisor",
            "outcome_reading",
            {"kache_events_unclaimed": "2", "kache_log_resyncs": "1"},
            moment,
        ),
        Record(
            "supervisor",
            "outcome_reading",
            {"kache_events_unclaimed": "3", "kache_events_malformed": "4"},
            moment,
        ),
    )
    section = typ.cast(
        "dict[str, typ.Any]",
        report(Window(records, seconds=3600, truncated=False))["cache_outcomes"],
    )
    expected = {"unclaimed": 5, "malformed": 4, "resyncs": 1, "overflow": 0}
    expected["read_errors"] = 0
    assert section["kache_evidence"] == expected, (
        "The report states how much of the log nobody claimed or could read"
    )


def test_the_status_line_names_the_unclaimed_and_unreadable_events() -> None:
    """The operator sees a foreign or broken log without querying the journal."""
    lines = outcome_lines({
        "cache_outcomes": {
            "enabled": True,
            "attributed": 1,
            "outcomes": 2,
            "labelled": 1,
            "readings": 0,
            "label_evidence": {"unclaimed": 3, "malformed": 0, "resyncs": 2},
        }
    })
    assert "kache log: resyncs 2, unclaimed 3" in lines[0], lines[0]
