"""Request observation guards isolate diagnostic faults and preserve control flow."""

import collections.abc as cabc
import selectors
from unittest import mock

import pytest

from buildlimits import request_observation
from buildlimits.journal_priority import Priority
from buildlimits.request_observation import RequestObservation
from buildlimits.requesters import Requests


class _RecordingMetrics:
    """Keep emitted events visible and optionally fail the metrics boundary."""

    def __init__(self) -> None:
        """Start with no events and no injected failure."""
        self.records: list[tuple[str, dict[str, object]]] = []
        self.failure: Exception | None = None

    def emit(self, event: str, **fields: object) -> bool:
        """Record one event, then raise the configured ordinary fault."""
        self.records.append((event, fields))
        if self.failure is not None:
            raise self.failure
        return True


@pytest.fixture
def observed_requests() -> cabc.Iterator[tuple[Requests, _RecordingMetrics]]:
    """Yield a real request table with a controllable metrics port."""
    metrics = _RecordingMetrics()
    with selectors.DefaultSelector() as selector:
        requests = Requests(
            selector,
            clock=lambda: 0.0,
            observation=RequestObservation(metrics=metrics),
        )
        yield requests, metrics


def test_observation_failure_emits_metric_and_warns_once_per_operation(
    observed_requests: tuple[Requests, _RecordingMetrics],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ordinary failures are suppressed, counted each time, and warned once."""
    requests, metrics = observed_requests
    journal = mock.Mock()
    monkeypatch.setattr(request_observation, "log", journal)

    for operation in ("finished_line", "finished_line", "admitted_line"):
        with requests.observe(operation):
            raise OSError("private diagnostic detail")

    assert [event for event, _fields in metrics.records] == [
        "observation_failure",
        "observation_failure",
        "observation_failure",
    ], "each failed operation is counted"
    assert [fields for _event, fields in metrics.records] == [
        {"operation": "finished_line"},
        {"operation": "finished_line"},
        {"operation": "admitted_line"},
    ], "metrics identify the bounded operation only"
    assert [call.args[0] for call in journal.call_args_list] == [
        "observation failed: finished_line (OSError)",
        "observation failed: admitted_line (OSError)",
    ], "each operation receives one warning"
    assert all(
        call.kwargs["priority"] is Priority.WARNING for call in journal.call_args_list
    ), "observation failures are warning-level diagnostics"
    assert requests.observation_failures == {"finished_line", "admitted_line"}, (
        "the warning budget is scoped by operation"
    )


def test_a_refusal_reports_a_failed_request_metric(
    observed_requests: tuple[Requests, _RecordingMetrics],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The production emit path reports a lost metric and completes the refusal."""
    requests, metrics = observed_requests
    monkeypatch.setattr(request_observation, "log", mock.Mock())
    emit = metrics.emit

    def refuse_request_metric(event: str, **fields: object) -> bool:
        """Lose only the request metric."""
        emit(event, **fields)
        if event == "request_finished":
            raise OSError("metric transport failed")
        return True

    monkeypatch.setattr(metrics, "emit", refuse_request_metric)

    requests._rejected("busy")

    assert metrics.records[-1] == (
        "observation_failure",
        {"operation": "request_metric"},
    ), "the lost metric is reported under its bounded operation"


def test_metric_failure_does_not_escape_observation_guard(
    observed_requests: tuple[Requests, _RecordingMetrics],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken metric port cannot replace the original diagnostic failure."""
    requests, metrics = observed_requests
    metrics.failure = RuntimeError("metric transport failed")
    journal = mock.Mock()
    monkeypatch.setattr(request_observation, "log", journal)

    with requests.observe("finished_line"):
        raise OSError("private diagnostic detail")

    assert metrics.records == [
        ("observation_failure", {"operation": "finished_line"})
    ], "the failed metric attempt retains its operation label"
    journal.assert_called_once_with(
        "observation failed: finished_line (OSError)", priority=Priority.WARNING
    )


def test_journal_failure_does_not_escape_or_repeat_warning_attempts(
    observed_requests: tuple[Requests, _RecordingMetrics],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken journal is suppressed and still consumes the warning budget."""
    requests, metrics = observed_requests
    journal = mock.Mock(side_effect=OSError("journal is unavailable"))
    monkeypatch.setattr(request_observation, "log", journal)

    for _ in range(2):
        with requests.observe("finished_line"):
            raise OSError("private diagnostic detail")

    assert len(metrics.records) == 2, "metric attempts continue after a journal fault"
    journal.assert_called_once_with(
        "observation failed: finished_line (OSError)", priority=Priority.WARNING
    )
    assert requests.observation_failures == {"finished_line"}, (
        "a refused warning does not retry on every request"
    )


def test_base_exception_propagates_without_observation_failure(
    observed_requests: tuple[Requests, _RecordingMetrics],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keyboard interrupts remain control signals, not observation failures."""
    requests, metrics = observed_requests
    journal = mock.Mock()
    monkeypatch.setattr(request_observation, "log", journal)

    with pytest.raises(KeyboardInterrupt, match="stop supervisor"):
        with requests.observe("finished_line"):
            raise KeyboardInterrupt("stop supervisor")

    assert metrics.records == [], "control signals are not counted as failures"
    journal.assert_not_called()
    assert not requests.observation_failures, (
        "control signals consume no warning budget"
    )


def test_successful_observation_emits_no_failure_diagnostic(
    observed_requests: tuple[Requests, _RecordingMetrics],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed observation is the negative control for failure reporting."""
    requests, metrics = observed_requests
    journal = mock.Mock()
    monkeypatch.setattr(request_observation, "log", journal)

    with requests.observe("finished_line"):
        pass

    assert metrics.records == [], "success emits no failure metric"
    journal.assert_not_called()
    assert not requests.observation_failures, "success consumes no warning budget"
