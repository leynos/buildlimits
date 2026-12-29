"""Read-only label views and malformed report input boundaries."""

from pathlib import Path

from kache_label_fixtures import KacheLabelWorld

from buildlimits.metrics_records import Record
from buildlimits.metrics_report_kache import kache_section


def test_label_views_preserve_request_and_tail_state(tmp_path: Path) -> None:
    """Diagnostic queries preserve evidence collection through the public source."""
    from buildlimits.effects import Exit

    world = KacheLabelWorld(tmp_path)
    world.admit("g1", "/out/1")
    world.write("local_hit")
    labels = world.labels
    evidence = dict(labels.evidence)
    fallbacks = dict(labels.fallbacks)
    for _ in range(3):
        assert dict(labels.evidence) == evidence, "evidence reads leave counters stable"
        assert dict(labels.fallbacks) == fallbacks, (
            "fallback reads leave counters stable"
        )
    assert world.end("g1") == "hit", "queries preserve the planned request and event"
    assert labels.take("g1", Exit(code=0, signal=None)) is None, (
        "collection remains once-only"
    )


def test_invalid_report_counts_are_visible_without_losing_valid_fields() -> None:
    """A directly constructed invalid record cannot abort report projection."""
    fields = {"kache_events_malformed": "broken", "kache_events_overflow": "4"}
    record = Record("supervisor", "outcome_reading", fields, None)
    section = kache_section((record,))["kache_evidence"]
    expected = {
        "unclaimed": 0,
        "malformed": 0,
        "resyncs": 0,
        "overflow": 4,
        "read_errors": 0,
        "invalid_fields": 1,
    }
    assert section == expected, "only the invalid contribution is skipped and counted"
    assert fields["kache_events_malformed"] == "broken", "input is unchanged"
