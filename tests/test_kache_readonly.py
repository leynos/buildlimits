"""Read-only label views and malformed report input boundaries."""

import typing as typ
from pathlib import Path

from kache_label_fixtures import KacheLabelWorld

if typ.TYPE_CHECKING:
    from buildlimits.kache_labels import KacheLabels
from buildlimits.metrics_records import Record
from buildlimits.metrics_report_kache import kache_section


def _label_state(labels: KacheLabels) -> tuple[object, ...]:
    """Capture immutable request and evidence state for query assertions.

    Returns
    -------
    tuple[object, ...]
        A detached record of cursor, counters, events and remembered requests.
    """
    tail = labels._tail
    return (
        tail.offset,
        tail.events,
        tail.counts.copy(),
        tuple(
            (key, item.request, item.can_join, item.is_collected)
            for key, item in labels._requests.items()
        ),
    )


def test_label_views_preserve_request_and_tail_state(tmp_path: Path) -> None:
    """Reading diagnostic mappings cannot collect or expire requests."""
    world = KacheLabelWorld(tmp_path)
    world.admit("g1", "/out/1")
    labels = world.labels
    before = _label_state(labels)
    dict(labels.evidence)
    dict(labels.fallbacks)
    after = _label_state(labels)
    assert after == before, "diagnostic queries preserve admission and evidence state"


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
