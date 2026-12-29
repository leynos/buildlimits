"""Drain diagnostics expose rejected delivery without repeating transitions."""

import dataclasses as dc
import typing as typ
from unittest import mock

import pytest
from test_drain_release_transaction import _release_scene

from buildlimits import (
    drain_guidance,
    drain_metrics,
    server_drain,
    server_release,
    settlement_transitions,
)
from buildlimits.metrics import Metrics
from buildlimits.server_drain import DrainState

if typ.TYPE_CHECKING:
    from conftest import RecordingSink


@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("entry", ["prepared", "wrapper"])
def test_settlement_delivery_reports_rejection_and_attempts_both_sinks(
    raises: bool, accepted: bool, entry: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused metric still allows the independent journal delivery."""
    _ledger, fakes, ports = _release_scene()
    metric = mock.Mock(
        return_value=accepted, side_effect=ValueError("closed") if raises else None
    )
    journal = mock.Mock()
    monkeypatch.setattr(type(fakes.metrics), "emit", metric)
    monkeypatch.setattr(type(fakes.journal), "write", journal)
    selection = server_release.Settlement((), {"g1": 0.0})
    report = settlement_transitions.prepare_settlement({}, now=0.0, selection=selection)
    if entry == "prepared":
        result = drain_metrics.record_prepared_settlement(
            ports, report, drain_guidance.settlement_lines(report, ports.cache_name)
        )
    else:
        result = drain_metrics.record_settlement(ports, {"g1": -1.0}, now=0.0)
    assert result is (accepted and not raises), "report sink acceptance explicitly"
    metric.assert_called_once()
    journal.assert_called_once()


def test_readability_delivery_reports_rejection_without_replaying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rejected diagnostics are discarded while the observed state advances."""
    _ledger, fakes, ports = _release_scene()
    metric = mock.Mock(return_value=False)
    monkeypatch.setattr(type(fakes.metrics), "emit", metric)
    state = DrainState()
    assert not drain_metrics.record_load_state(
        ports.metrics, ports.ledger.counts, was_unknown=state.load_unknown, unknown=True
    ), "return sink rejection"
    assert not state.load_unknown, (
        "the reporting helper leaves state assignment to the command"
    )
    state.load_unknown = True
    assert drain_metrics.record_load_state(
        ports.metrics, ports.ledger.counts, was_unknown=state.load_unknown, unknown=True
    ), "unchanged state needs no delivery"
    metric.assert_called_once()


def test_release_report_matches_the_committed_interval(
    metric_sink: RecordingSink,
) -> None:
    """The returned token and journal records share the mature interval."""
    _ledger, _fakes, ports = _release_scene()
    ports = dc.replace(ports, metrics=Metrics(metric_sink))
    state = DrainState(settling_since={"g1": -6.0})
    assert server_drain.release_drained_tokens(state, ports), "the token returns"
    completed = metric_sink.of_event("server_drain_settle")
    released = metric_sink.of_event("server_drain_released")
    assert len(completed) == len(released) == 1, "one committed release is observed"
    assert (
        completed[0]["BUILD_LIMITS_SETTLE_SECONDS"]
        == released[0]["BUILD_LIMITS_SETTLE_SECONDS"]
    ), "wire reports share interval evidence"
    assert float(released[0]["BUILD_LIMITS_SETTLE_SECONDS"]) == pytest.approx(6.0), (
        "the mature duration is preserved"
    )
