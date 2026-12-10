"""The label rate and the reason distribution are reported to the operator."""

import datetime as dt
import typing as typ

import pytest

from buildlimits.metrics_query import Window
from buildlimits.metrics_records import Record
from buildlimits.metrics_report import report
from buildlimits.status_render_outcomes import outcome_lines


def _outcome(result: str, attribution: str, reason: str) -> Record:
    """Build one ``cache_outcome`` telemetry record."""
    return Record(
        "supervisor",
        "cache_outcome",
        {
            "cache_result": result,
            "outcome_attribution": attribution,
            "outcome_reason": reason,
            "crate_origin": "registry",
            "child_sighting": "unavailable",
        },
        dt.datetime(2026, 12, 9, 12, tzinfo=dt.UTC),
    )


def _report(records: tuple[Record, ...]) -> dict[str, typ.Any]:
    """Build the metrics report over ``records`` and return its outcome section."""
    window = Window(records, seconds=3600, truncated=False)
    return typ.cast("dict[str, typ.Any]", report(window)["cache_outcomes"])


def test_the_metrics_report_states_the_label_rate() -> None:
    """Two labels in five outcomes is a rate of 0.4, with every reason shown."""
    section = _report((
        _outcome("hit", "request", "none"),
        _outcome("miss", "request", "none"),
        _outcome("failed", "request", "none"),
        _outcome("unattributed", "none", "shim_unreported"),
        _outcome("unattributed", "none", "window_overflow"),
    ))

    assert section["labelled"] == 2, "only hit and miss are labels"
    assert section["label_rate"] == pytest.approx(0.4), "two of five outcomes"
    assert section["reasons"] == {
        "none": 3,
        "shim_unreported": 1,
        "window_overflow": 1,
    }, "the reason distribution is reported"
    assert section["attributions"]["request"] == 3, "the new attribution is counted"


def test_the_label_rate_is_absent_without_outcomes() -> None:
    """No outcomes is not a zero rate."""
    section = _report((
        Record(
            "supervisor",
            "outcome_reading",
            {"outcome_reason": "none", "readings_skipped": "1"},
            dt.datetime(2026, 12, 9, 12, tzinfo=dt.UTC),
        ),
    ))

    assert section["label_rate"] is None, section


def test_the_status_line_states_the_label_rate_and_the_fallbacks() -> None:
    """The status section needs no journal query to show the rate."""
    lines = outcome_lines({
        "cache_outcomes": {
            "enabled": True,
            "attributed": 3,
            "outcomes": 5,
            "labelled": 2,
            "readings": 0,
            "label_fallbacks": {"compiler_unresolved": 2},
        }
    })

    assert len(lines) == 1, lines
    assert "2 labelled of 5 outcomes" in lines[0], lines[0]
    assert "compiler_unresolved 2" in lines[0], lines[0]
