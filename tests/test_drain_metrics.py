"""Exact-once drain actions, fixed observations and fault recovery boundaries."""

import copy
import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits import drain_metrics
from buildlimits.drain_metrics import DrainMetrics
from buildlimits.drain_summary import SuccessSummary
from buildlimits.journal_native import JournalSink
from buildlimits.metrics import Metrics
from buildlimits.metrics_schema import VOCABULARIES
from buildlimits.sccache import LiveCacheWorkError, SccacheError

if typ.TYPE_CHECKING:
    from pathlib import Path

    from conftest import RecordingSink

    from buildlimits.metrics import MetricsPort


def _raise(error: Exception) -> typ.Never:
    """Raise the supplied object to check transparent exception preservation."""
    raise error


def _states(sink: RecordingSink) -> list[str]:
    """List the drain states a sink received, in order.

    Returns
    -------
    list[str]
        One state per recorded observation.
    """
    return [record["BUILD_LIMITS_DRAIN_STATE"] for record in sink.records]


def _repeat_one_success(port: MetricsPort) -> None:
    """Report the same successful drain twice through ``port``.

    Parameters
    ----------
    port : MetricsPort
        The observation boundary under test.

    Notes
    -----
    The summary clock stands still so the second success cannot be summarized
    away by elapsed time: only the port's answer decides whether it is written.
    """
    observer = DrainMetrics(
        port, summary=SuccessSummary(clock=lambda: 0.0, interval=600.0)
    )
    observer.call("terminate", lambda: None)
    observer.call("terminate", lambda: None)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (OSError("private path"), ("failed", "os_error", "1")),
        (SccacheError("private manager"), ("failed", "control_error", "1")),
        (LiveCacheWorkError("private live work"), ("pending", "live_work", "0")),
    ],
)
def test_action_error_identity_and_fixed_classification(
    metric_sink, error: Exception, expected: tuple[str, str, str]
) -> None:
    """Errors retain identity and cause while telemetry contains fixed tokens only."""
    state, reason, failures = expected
    observer = DrainMetrics(Metrics(metric_sink))
    cause = ValueError("private original cause")
    error.__cause__ = cause
    with pytest.raises(type(error)) as caught:
        observer.call("accounted_cache", lambda: _raise(error))
    assert caught.value is error and caught.value.__cause__ is cause, (
        "the action error and its original chain are unchanged"
    )
    record = metric_sink.records[0]
    assert record["BUILD_LIMITS_DRAIN_STATE"] == state, "fixed state classification"
    assert record["BUILD_LIMITS_DRAIN_REASON"] == reason, "fixed error category"
    assert record["BUILD_LIMITS_DRAIN_FAILURES"] == failures, "live work is not a fault"
    assert "private" not in str(record), "raw errors never become observations"


def test_pending_does_not_clear_fault(metric_sink) -> None:
    """A populated scope cannot claim probe recovery until a successful empty result."""
    observer = DrainMetrics(Metrics(metric_sink))
    with pytest.raises(OSError, match=r"^private$"):
        observer.call("empty_check", lambda: _raise(OSError("private")))
    assert observer.call("empty_check", lambda: True, pending=bool) is True, (
        "live scopes remain pending"
    )
    assert observer.call("empty_check", lambda: False, pending=bool) is False, (
        "empty result remains unchanged"
    )
    observer.call("empty_check", lambda: False, pending=bool)
    assert _states(metric_sink) == ["failed", "pending", "recovered", "completed"], (
        "only the first non-pending successful probe clears a fault"
    )
    assert metric_sink.records[-1]["BUILD_LIMITS_DRAIN_RECOVERIES"] == "1", (
        "one fault recovers once"
    )


def test_control_cycle_avoids_healthy_tick_spam(metric_sink) -> None:
    """Only faults and complete recovery cycles produce control-loop observations."""
    observer = DrainMetrics(Metrics(metric_sink))
    for _ in range(3):
        observer.control_cycle(lambda: None)
    assert metric_sink.records == [], "healthy select/dispatch/tick has no record"
    with pytest.raises(RuntimeError):
        observer.control_cycle(lambda: _raise(RuntimeError("private")))
    observer.call("control_loop", lambda: None, pending=lambda _: True)
    observer.control_cycle(lambda: None)
    observer.control_cycle(lambda: None)
    records = metric_sink.records
    assert [record["BUILD_LIMITS_DRAIN_STATE"] for record in records] == [
        "failed",
        "pending",
        "recovered",
    ], "fallback ticks are progress, never full-cycle recovery"
    assert records[-1]["BUILD_LIMITS_DRAIN_ATTEMPTS"] == "3", (
        "fault, fallback, and full recovery are attempts"
    )
    assert records[-1]["BUILD_LIMITS_DRAIN_RECOVERIES"] == "1", (
        "only the complete cycle recovers"
    )


def test_throwing_port_and_classifier_preserve_action(metric_sink) -> None:
    """Observer failures cannot change values, action count or exceptions."""
    from test_pressure_metrics import FailingPort

    calls: list[int] = []
    observer = DrainMetrics(FailingPort())
    result = object()
    assert observer.call("terminate", lambda: calls.append(1) or result) is result, (
        "port failure preserves result"
    )
    error = OSError("private")
    with pytest.raises(OSError, match=r"^private$") as caught:
        observer.call("terminate", lambda: _raise(error))
    assert caught.value is error, "emission failure does not replace the action fault"
    observer = DrainMetrics(Metrics(metric_sink))
    assert (
        observer.call(
            "empty_check",
            lambda: result,
            pending=lambda _: _raise(RuntimeError("private")),
        )
        is result
    ), "classification failure cannot change the action result"
    assert calls == [1], "the action executes exactly once"


def test_unknown_operations_execute_without_labels(metric_sink) -> None:
    """Arbitrary operations cannot enlarge the fixed observer state or leak identity."""
    observer = DrainMetrics(Metrics(metric_sink))
    result = object()
    assert observer.call("/private/scope", lambda: result) is result, (
        "unknown labels preserve operation"
    )
    assert metric_sink.records == [], "unknown operations do not emit a new label"
    assert set(observer._attempts) == VOCABULARIES["drain_operation"], (
        "state contains only the fixed operation vocabulary"
    )


@given(history=st.lists(st.booleans(), min_size=1, max_size=30))
def test_drain_recovery_history(history: list[bool]) -> None:
    """Records and their counters match an independent history model."""
    from conftest import RecordingSink

    sink = RecordingSink()
    observer = DrainMetrics(Metrics(sink), summary=SuccessSummary(clock=lambda: 0.0))
    faults = recoveries = expected_records = 0
    faulted = False
    last_state = None
    for index, failed in enumerate(history):
        if failed:
            faults += 1
            faulted = True
            state = "failed"
            with pytest.raises(OSError, match=r"^private$"):
                observer.call("terminate", lambda: _raise(OSError("private")))
        else:
            state = "recovered" if faulted else "completed"
            recoveries += int(faulted)
            faulted = False
            observer.call("terminate", lambda: None)
        if state == "completed" and last_state == "completed":
            assert len(sink.records) == expected_records, (
                "a repeated success within the summary interval is not recorded"
            )
            continue
        expected_records += 1
        last_state = state
        assert len(sink.records) == expected_records, "a state change is recorded"
        record = sink.records[-1]
        assert int(record["BUILD_LIMITS_DRAIN_ATTEMPTS"]) == index + 1, (
            "each call is one attempt"
        )
        assert int(record["BUILD_LIMITS_DRAIN_FAILURES"]) == faults, (
            "only failed actions count"
        )
        assert int(record["BUILD_LIMITS_DRAIN_RECOVERIES"]) == recoveries, (
            "nonpending successes recover faults"
        )


def test_a_success_with_nothing_recorded_before_is_never_a_repeat() -> None:
    """The first success of an operation is a state change, not a repeat."""
    summary = SuccessSummary(clock=lambda: 0.0)

    assert not summary.is_repeat("terminate", "completed"), (
        "an operation with no recorded state has nothing to repeat"
    )
    summary.recorded("terminate", "completed")
    assert not summary.is_repeat("empty_check", "completed"), (
        "each operation keeps its own interval"
    )


@pytest.mark.parametrize("state", ["failed", "pending", "recovered"])
def test_only_a_completed_that_follows_a_completed_is_a_repeat(state: str) -> None:
    """A failure, pending work or a recovery always changes the record."""
    summary = SuccessSummary(clock=lambda: 0.0)
    summary.recorded("terminate", "completed")

    assert not summary.is_repeat("terminate", state), (
        "only a plain success can repeat a plain success"
    )


def test_the_interval_runs_from_the_record_and_not_from_the_call() -> None:
    """A recorded success restarts the interval that suppresses the next one."""
    now = [0.0]
    summary = SuccessSummary(clock=lambda: now[0], interval=600.0)
    summary.recorded("terminate", "completed")

    now[0] = 599.0
    assert summary.is_repeat("terminate", "completed"), (
        "inside the interval the success repeats the record"
    )
    now[0] = 600.0
    assert not summary.is_repeat("terminate", "completed"), (
        "the interval boundary brings a fresh record"
    )
    summary.recorded("terminate", "completed")
    now[0] = 601.0
    assert summary.is_repeat("terminate", "completed"), (
        "the interval runs from the record, so a fresh record restarts it"
    )


def test_is_repeat_is_a_query_that_leaves_the_summary_unchanged() -> None:
    """Asking twice returns the same answer without recording or consuming."""
    summary = SuccessSummary(clock=lambda: 5.0, interval=600.0)
    summary.recorded("terminate", "completed")
    before = copy.deepcopy(vars(summary))

    assert summary.is_repeat("terminate", "completed"), "a recent success repeats"
    assert summary.is_repeat("terminate", "completed"), (
        "a second query answers the same, so the first consumed no interval"
    )
    assert vars(summary) == before, "the query records nothing"


def test_a_lost_record_does_not_silence_the_next_identical_success() -> None:
    """The summary remembers what the sink accepted, so a failed write repeats."""

    class FailOnce:
        """Refuse the first record and accept later ones."""

        def __init__(self) -> None:
            """Start with one refused record remaining."""
            self.calls = 0
            self.refused = False

        def emit(self, event: str, **_fields: object) -> bool:
            """Fail once, as an unavailable journal would."""
            del event
            self.calls += 1
            if not self.refused:
                self.refused = True
                msg = "journal unavailable"
                raise OSError(msg)
            return True

    port = FailOnce()
    _repeat_one_success(port)
    assert port.calls == 2, (
        "the success after a lost record is written rather than summarized away"
    )


def test_an_undelivered_record_does_not_silence_the_next_identical_success(
    tmp_path: Path,
) -> None:
    """The production port reports a lost datagram, so the summary holds nothing.

    ``Metrics`` absorbs transport failures instead of raising them, so only the
    port's answer can tell this caller that the operator saw nothing.
    """
    emitter = Metrics(JournalSink(tmp_path / "absent"))
    _repeat_one_success(emitter)
    assert emitter.dropped_records == 2, (
        "each identical success is offered again while the journal socket is absent"
    )


def test_repeated_successes_are_summarized(metric_sink) -> None:
    """Healthy drains write one record per interval, with current counters."""
    now = [0.0]
    observer = DrainMetrics(
        Metrics(metric_sink),
        summary=SuccessSummary(clock=lambda: now[0], interval=600.0),
    )
    for moment in (0.0, 1.0, 599.0):
        now[0] = moment
        observer.call("terminate", lambda: None)
    assert len(metric_sink.records) == 1, "repeats inside the interval are quiet"
    now[0] = 600.0
    observer.call("terminate", lambda: None)
    assert len(metric_sink.records) == 2, "the interval brings a summary record"
    assert metric_sink.records[-1]["BUILD_LIMITS_DRAIN_ATTEMPTS"] == "4", (
        "the summary carries every attempt since the last record"
    )
    observer.call("empty_check", lambda: None)
    assert len(metric_sink.records) == 3, "each operation keeps its own interval"


def test_success_after_pending_work_is_recorded(metric_sink) -> None:
    """Live work that drains is a state change, so it is never summarized away."""
    observer = DrainMetrics(
        Metrics(metric_sink), summary=SuccessSummary(clock=lambda: 0.0)
    )
    for is_live in (False, True, True, False, False):
        observer.call("empty_check", lambda is_live=is_live: is_live, pending=bool)
    assert _states(metric_sink) == ["completed", "pending", "pending", "completed"], (
        "pending work is always recorded, and so is the success that ends it"
    )


def test_counter_saturation_and_operation_independence(
    metric_sink, monkeypatch
) -> None:
    """Repeated faults saturate independently and a new instance resets counters."""
    monkeypatch.setattr(drain_metrics, "MAX_COUNTER", 2)
    observer = DrainMetrics(Metrics(metric_sink))
    for _ in range(4):
        with pytest.raises(OSError, match=r"^private$"):
            observer.call("terminate", lambda: _raise(OSError("private")))
    observer.call("escalate", lambda: None)
    assert metric_sink.records[-2]["BUILD_LIMITS_DRAIN_ATTEMPTS"] == "2", (
        "attempts saturate"
    )
    assert metric_sink.records[-2]["BUILD_LIMITS_DRAIN_FAILURES"] == "2", (
        "faults saturate"
    )
    assert metric_sink.records[-1]["BUILD_LIMITS_DRAIN_ATTEMPTS"] == "1", (
        "operation and instance counts are independent"
    )
    assert metric_sink.records[-1]["BUILD_LIMITS_DRAIN_STATE"] == "completed", (
        "another operation has no inherited fault"
    )
    DrainMetrics(Metrics(metric_sink)).call("terminate", lambda: None)
    assert metric_sink.records[-1]["BUILD_LIMITS_DRAIN_ATTEMPTS"] == "1", (
        "operation and instance counts are independent"
    )
    assert metric_sink.records[-1]["BUILD_LIMITS_DRAIN_FAILURES"] == "0", (
        "new instance resets faults"
    )
