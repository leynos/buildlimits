"""Bounded vocabulary, numeric limits, failure isolation and secrecy."""

import math
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits.effects import Exit
from buildlimits.metrics import MAX_COUNTER, Metrics, exit_outcome, refusal_reason


def test_metrics_drop_individual_fields_without_leaking(metric_sink) -> None:
    """Names and values outside the contract never reach the transport."""
    warnings: list[str] = []
    emitter = Metrics(metric_sink, warn=warnings.append)
    emitter.emit(
        "request_finished",
        outcome="completed",
        wait_seconds=1.23456,
        queued=True,
        env="secret=/private/crate",
        reason="secret",
        **{"/private/token": "private", "_PID": 123},
    )
    record = metric_sink.records[0]
    assert record["BUILD_LIMITS_WAIT_SECONDS"] == "1.235", "milliseconds rounded"
    assert record["BUILD_LIMITS_OUTCOME"] == "completed", "valid fields preserved"
    assert emitter.dropped_fields == 5, "each bad field drops independently"
    assert len(warnings) == 1, "warning is bounded across failures"
    assert "private" not in str(record) + str(warnings), "secrets never leave emitter"


@pytest.mark.parametrize("value", [True, -1, math.nan, math.inf, "12", {}, None])
def test_invalid_durations_are_dropped(metric_sink, value: object) -> None:
    """Only finite non-negative numeric durations can be measured."""
    Metrics(metric_sink).emit("request_finished", runtime_seconds=value)
    assert "BUILD_LIMITS_RUNTIME_SECONDS" not in metric_sink.records[0], (
        "invalid dropped"
    )


@given(value=st.integers(min_value=0))
def test_counters_are_capped(value: int) -> None:
    """An arbitrarily large counter never exceeds the schema cap."""
    from buildlimits.metrics import bounded_field

    assert bounded_field("connection_attempts", value) == str(
        min(value, MAX_COUNTER)
    ), "bounded count"


@pytest.mark.parametrize(
    ("exit_", "expected"),
    [
        (Exit(code=0), "completed"),
        (Exit(code=9), "failed"),
        (Exit(signal=15), "signalled"),
        (Exit(), "unknown"),
    ],
)
def test_exit_classification(exit_: Exit, expected: str) -> None:
    """Compiler identity and raw status numbers are unnecessary labels."""
    assert exit_outcome(exit_) == expected, "ending classified"


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("launch-failed", "launch_failed"),
        ("bad-request", "bad_request"),
        ("attributes", "attributes"),
        ("descriptors", "descriptors"),
        ("/secret/error", "other"),
    ],
)
def test_refusal_mapping(reason: str, expected: str) -> None:
    """Unknown reasons collapse to a single bounded category."""
    assert refusal_reason(reason) == expected, "refusal normalized"


def test_sink_and_warning_failures_are_isolated() -> None:
    """Neither transport nor diagnostic exceptions can escape emission."""
    broken = mock.Mock()
    broken.emit.side_effect = RuntimeError("secret raw transport error")

    warned: list[str] = []

    def broken_warning(message: str) -> None:
        """Fail as a broken diagnostic sink would."""
        warned.append(message)
        msg = "secret diagnostic error"
        raise RuntimeError(msg)

    emitter = Metrics(broken, warn=broken_warning)
    emitter.emit("request_finished")
    emitter.emit("request_finished")
    emitter.emit("secret event")
    assert emitter.dropped_records == 3, "all lost records counted"
    assert len(warned) == 1, "only one warning attempted"
    assert "secret" not in warned[0], "warning never echoes rejected content"


def test_invalid_event_drops_entire_record(metric_sink) -> None:
    """A plausible-looking but unknown event is never sent."""
    emitter = Metrics(metric_sink)
    emitter.emit("request_custom", queued=1)
    assert not metric_sink.records, "invalid event drops everything"
    assert emitter.dropped_records == 1, "drop counted"


def test_emission_reports_whether_the_record_reached_its_destination(
    metric_sink,
) -> None:
    """A kept record reports success; one the boundary refused does not."""
    emitter = Metrics(metric_sink)
    assert emitter.emit("request_finished"), "a kept record reports delivery"
    assert not emitter.emit("request_custom"), (
        "an unknown event reports that nothing was delivered"
    )


def test_stop_report_failure_event_uses_closed_reason_and_capped_count(
    metric_sink,
) -> None:
    """Stop-report diagnostics retain only bounded operation and count fields."""
    emitter = Metrics(metric_sink)
    emitter.emit(
        "stop_progress_failed",
        stop_progress_reason="notify",
        stop_progress_failure_count=MAX_COUNTER + 1,
        request_id=123,
    )
    assert metric_sink.records[0]["BUILD_LIMITS_STOP_PROGRESS_REASON"] == "notify", (
        "the closed operation token is retained"
    )
    assert metric_sink.records[0]["BUILD_LIMITS_STOP_PROGRESS_FAILURE_COUNT"] == str(
        MAX_COUNTER
    ), "the aggregate count is capped"
    assert "BUILD_LIMITS_REQUEST_ID" not in metric_sink.records[0], (
        "request identifiers are omitted"
    )

    emitter.emit("stop_progress_failed", stop_progress_reason="private detail")
    assert "BUILD_LIMITS_STOP_PROGRESS_REASON" not in metric_sink.records[1], (
        "unknown categories are rejected"
    )


def test_the_default_transport_reports_records_as_handled() -> None:
    """With no transport configured, nothing was asked to send and nothing lost."""
    emitter = Metrics()
    assert emitter.emit("request_finished"), "a deliberate discard is not a loss"
    assert emitter.dropped_records == 0, "no configured sink reports no failure"
    """A silent refusal is a lost record, not an accepted one."""

    class UndeliveredSink:
        """Report every record as undeliverable without raising."""

        @staticmethod
        def emit(_record, **_options: object) -> bool:
            """Refuse the record."""
            return False

    emitter = Metrics(UndeliveredSink())
    assert not emitter.emit("request_finished"), "the loss is reported"
    assert emitter.dropped_records == 1, "the loss is counted rather than hidden"


def test_gauge_snapshot_is_frozen() -> None:
    """A consumer cannot mutate admission through its gauge snapshot."""
    import dataclasses

    from buildlimits.admission import Admission

    counts = Admission().counts()
    name = dataclasses.fields(counts)[0].name
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(counts, name, 8)
