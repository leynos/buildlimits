"""The maintenance flags an archive or retention event publishes.

A run can meet more than one fault: the run-level reason names what stopped
it, and the maintenance booleans describe the state and baseline writes and
the removal-record retirement on their own. These tests pin that both events
carry every flag, including beside a primary reason.
"""

import datetime as dt
import typing as typ

import pytest
from outcome_archive_helpers import NOW

from buildlimits.metrics import Metrics
from buildlimits.outcome_archive_events import publish_run
from buildlimits.outcome_archive_report import Maintenance, RunReport

if typ.TYPE_CHECKING:
    from conftest import RecordingSink

_FINISHED = NOW + dt.timedelta(seconds=2)

_OPERATIONS = [("archive", "archive_run"), ("retain", "retention_run")]
"""The operation each event name belongs to."""

_FLAGS = (
    "STATE_WRITTEN",
    "BASELINE_WRITTEN",
    "MARKERS_CLEARED",
)
"""The maintenance steps every firing reports."""


@pytest.mark.parametrize(("operation", "event"), _OPERATIONS, ids=str)
def test_a_completed_firing_publishes_every_maintenance_flag(
    metric_sink: RecordingSink,
    operation: typ.Literal["archive", "retain"],
    event: str,
) -> None:
    """A firing that completed every step publishes each flag as written."""
    report = RunReport(
        status="ok",
        operation=operation,
        started_at=NOW,
        finished_at=_FINISHED,
    )

    publish_run(Metrics(metric_sink, source="adapter"), report)

    (record,) = metric_sink.records
    assert record["BUILD_LIMITS_EVENT"] == event, "the operation names the event"
    for flag in _FLAGS:
        assert record[f"BUILD_LIMITS_MAINTENANCE_{flag}"] == "1", (
            f"the {flag} step is published on its own"
        )


@pytest.mark.parametrize(("operation", "event"), _OPERATIONS, ids=str)
def test_a_combined_failure_publishes_each_maintenance_flag(
    metric_sink: RecordingSink,
    operation: typ.Literal["archive", "retain"],
    event: str,
) -> None:
    """A baseline or cleanup fault beside a primary reason stays visible.

    The run-level reason names the fault that stopped the run. The maintenance
    flags are published separately, so a concurrent failure is not hidden by
    that primary reason.
    """
    report = RunReport(
        status="failed",
        operation=operation,
        started_at=NOW,
        finished_at=_FINISHED,
        reason="unreadable",
        maintenance=Maintenance(
            state_written=True,
            baseline_written=False,
            markers_cleared=False,
        ),
    )

    publish_run(Metrics(metric_sink, source="adapter"), report)

    (record,) = metric_sink.records
    assert record["BUILD_LIMITS_EVENT"] == event, "the operation names the event"
    assert record["BUILD_LIMITS_ARCHIVE_REASON"] == "unreadable", (
        "the primary reason is unchanged"
    )
    assert record["BUILD_LIMITS_MAINTENANCE_STATE_WRITTEN"] == "1", (
        "the successful step is still published"
    )
    assert record["BUILD_LIMITS_MAINTENANCE_BASELINE_WRITTEN"] == "0", (
        "the baseline fault is published beside the primary reason"
    )
    assert record["BUILD_LIMITS_MAINTENANCE_MARKERS_CLEARED"] == "0", (
        "the cleanup fault is published beside the primary reason"
    )
