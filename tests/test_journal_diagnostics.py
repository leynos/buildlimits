"""A diagnostic about a counted operation does not count it again."""

import json
import typing as typ
from unittest import mock

import pytest
from conftest import RecordingSink
from outcome_result_waits import wait_for_results
from outcome_sealing_helpers import open_writer
from outcome_store_helpers import close_writer
from outcome_test_helpers import STORE_EPOCH, record_after
from segment_test_helpers import history_policy

from buildlimits import outcome_store_restart, outcome_store_state
from buildlimits.journal_success import JournalPolicy
from buildlimits.metrics import Metrics
from buildlimits.metrics_query import Window
from buildlimits.metrics_records import SUPERVISOR_UNIT, _decode
from buildlimits.metrics_report import report
from buildlimits.outcome_store import StoreWriter
from buildlimits.outcome_telemetry import OutcomeTelemetry
from buildlimits.predict.observer_accounting import observer_accounting

if typ.TYPE_CHECKING:
    from pathlib import Path

    from buildlimits.outcome_ports import StoreResult


def _events(results: tuple[StoreResult, ...], operation: str) -> int:
    """Add up the operations the results of one kind stand for."""
    return sum(result.events for result in results if result.operation == operation)


@pytest.mark.parametrize("mode", ["summary", "each"])
def test_a_seal_that_reports_a_backlog_counts_once(tmp_path: Path, mode: str) -> None:
    """The backlog is news about the seal, not a second seal."""
    with open_writer(tmp_path / "cache-outcomes.jsonl") as writer:
        for minute in range(5):
            writer.append(record_after(minute))
        # Taken before the close, whose final flush seals the last row.
        results = wait_for_results(writer, operation="seal", reason="archive_backlog")

    assert any(result.reason == "archive_backlog" for result in results), (
        "the fourth seal crosses the backlog step"
    )
    assert _events(results, "seal") == 4, "five rows at one a segment seal four times"

    sink = RecordingSink()
    telemetry = OutcomeTelemetry(Metrics(sink), policy=JournalPolicy.from_setting(mode))
    for result in results:
        telemetry.store_result(result)
    telemetry.flush(0.0, force=True)
    written = sum(
        int(record["BUILD_LIMITS_STORE_EVENTS"])
        for record in sink.records
        if record["BUILD_LIMITS_STORE_OPERATION"] == "seal"
    )
    assert written == 4, "the journal holds four seals"


@pytest.mark.parametrize(
    "fault",
    [
        (outcome_store_restart, "drop_torn_tail", mock.Mock(side_effect=OSError)),
        (
            outcome_store_state.StoreFiles,
            "measure_active",
            mock.Mock(return_value=None),
        ),
        (outcome_store_restart, "restart_active", mock.Mock(return_value=False)),
    ],
    ids=["torn-tail-unrepaired", "size-unreadable", "header-not-installed"],
)
def test_a_load_that_cannot_settle_counts_once(
    tmp_path: Path, fault: tuple[object, str, mock.Mock]
) -> None:
    """The settling failure is news about the load that was already counted."""
    target, name, stand_in = fault
    with mock.patch.object(target, name, stand_in):
        writer = StoreWriter(
            tmp_path / "cache-outcomes.jsonl",
            policy=history_policy(1024),
            wall_clock=lambda: STORE_EPOCH,
        )
        close_writer(writer)
    results = writer.take_results()

    loads = [result.reason for result in results if result.operation == "load"]
    assert len(loads) == 2, "the load and what went wrong after it"
    assert _events(results, "load") == 1, "one load"


def test_readers_count_a_diagnostic_as_a_reason_and_not_an_operation() -> None:
    """``store_events`` of zero keeps the reason visible."""
    base = {
        "BUILD_LIMITS_SCHEMA": "1",
        "BUILD_LIMITS_SOURCE": "supervisor",
        "BUILD_LIMITS_EVENT": "outcome_store",
        "BUILD_LIMITS_STORE_OPERATION": "seal",
        "BUILD_LIMITS_STORE_RECORDS": "8",
        "BUILD_LIMITS_STORE_DISCARDED": "0",
        "_SYSTEMD_USER_UNIT": SUPERVISOR_UNIT,
    }
    records = _decode(
        [
            json.dumps(
                base
                | {"BUILD_LIMITS_STORE_REASON": reason}
                | {"BUILD_LIMITS_STORE_EVENTS": events}
            )
            for reason, events in (("none", "1"), ("archive_backlog", "0"))
        ],
        "all",
    )
    document = report(Window(records, 3600, False))
    store = typ.cast("dict[str, dict[str, object]]", document["cache_outcomes"])[
        "store"
    ]

    assert store["operations"] == {"seal": 1}, "one seal"
    assert store["reasons"] == {"archive_backlog": 1, "none": 1}, "both reasons seen"
    observed = observer_accounting(records)
    assert observed.by_store_operation == {"seal": 1}, "one seal"
    assert not observed.by_store_reason, "the observer counts discarded rows only"
