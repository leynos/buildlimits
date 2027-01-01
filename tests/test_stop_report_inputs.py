"""Stop reporting copes with odd inputs, and its record reaches the report."""

import json
import math
import typing as typ
from unittest import mock

import pytest
from journal_fixtures import journal_runner

from buildlimits import metrics_query, status_render
from buildlimits.config import ConfigError, SupervisorConfig, validate
from buildlimits.metrics_records import SUPERVISOR_UNIT
from buildlimits.metrics_report import report
from buildlimits.stop_report_publication import ReportSinks, record_failure


@pytest.mark.parametrize("stage", [[], {}, 7, None])
def test_a_malformed_stop_stage_adds_no_line(stage: object) -> None:
    """The protocol leaves the field unchecked, so the renderer must cope."""
    assert not status_render._stop_lines({"stop_stage": stage}), "no stop line"


@pytest.mark.parametrize("field", ["drain_timeout_seconds", "cancel_grace_seconds"])
def test_a_timeout_that_is_not_a_number_is_refused(field: str) -> None:
    """A stop measured against ``nan`` would never be reported as slow."""
    changed: dict[str, typ.Any] = {field: math.nan}
    with pytest.raises(ConfigError, match="timeouts must be positive"):
        validate(SupervisorConfig(**changed))


def test_a_stop_record_is_kept_in_the_report_history() -> None:
    """The fields the query asks for survive decoding."""
    entry = {
        "BUILD_LIMITS_SCHEMA": "1",
        "BUILD_LIMITS_SOURCE": "supervisor",
        "BUILD_LIMITS_EVENT": "stop_progress",
        "BUILD_LIMITS_STOP_STAGE": "blocked",
        "BUILD_LIMITS_STOP_SECONDS": "601.0",
        "_SYSTEMD_USER_UNIT": SUPERVISOR_UNIT,
    }

    document = report(metrics_query.query(runner=journal_runner(json.dumps(entry))))

    (record,) = typ.cast("list[dict[str, typ.Any]]", document["history"])
    kept = {"stop_stage": "blocked", "stop_seconds": "601.000"}
    assert record["fields"] == kept, "the stop fields survive decoding"


def test_a_failing_gauge_reader_does_not_cost_the_failure_event() -> None:
    """The counts are read apart from the metric write."""
    metric = mock.Mock()
    reader = mock.Mock(side_effect=RuntimeError("private"))

    record_failure(
        ReportSinks(mock.Mock(), metric, counts=reader), "claim", RuntimeError
    )

    metric.assert_called_once_with(
        "stop_progress_failed",
        stop_progress_reason="claim",
        stop_progress_failure_count=1,
    )


@pytest.mark.parametrize("failing", ["journal", "metric"])
def test_an_interrupt_raised_by_a_failure_sink_propagates(failing: str) -> None:
    """Isolating the sinks does not swallow a process interrupt."""
    sinks = {"journal": mock.Mock(), "metric": mock.Mock()}
    sinks[failing].side_effect = KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        record_failure(
            ReportSinks(sinks["journal"], sinks["metric"]), "claim", RuntimeError
        )
