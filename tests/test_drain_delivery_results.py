"""Drain diagnostics expose rejected delivery without repeating transitions."""

from unittest import mock

import pytest
from test_drain_release_transaction import _release_scene

from buildlimits import drain_metrics, server_drain, server_release
from buildlimits.server_drain import DrainState


@pytest.mark.parametrize("raises", [False, True])
def test_settlement_delivery_reports_rejection_and_attempts_both_sinks(
    raises: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused metric still allows the independent journal delivery."""
    _ledger, fakes, ports = _release_scene()
    metric = mock.Mock(
        return_value=False, side_effect=ValueError("closed") if raises else None
    )
    journal = mock.Mock()
    monkeypatch.setattr(type(fakes.metrics), "emit", metric)
    monkeypatch.setattr(type(fakes.journal), "write", journal)
    selection = server_release.Settlement((), {"g1": 0.0})
    report = server_release.prepare_settlement({}, now=0.0, selection=selection)
    assert not drain_metrics.record_prepared_settlement(ports, report), (
        "report rejection"
    )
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
        ports.metrics, ports.ledger.counts, state, unknown=True
    ), "return sink rejection"
    assert state.load_unknown, "readability observation is remembered"
    assert drain_metrics.record_load_state(
        ports.metrics, ports.ledger.counts, state, unknown=True
    ), "unchanged state needs no delivery"
    metric.assert_called_once()


def test_release_prepares_settlement_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The report and release fields share one policy computation."""
    _ledger, _fakes, ports = _release_scene()
    prepare = mock.Mock(wraps=server_release.prepare_settlement)
    monkeypatch.setattr(server_release, "prepare_settlement", prepare)
    assert server_drain.release_drained_tokens(DrainState(), ports), "the token returns"
    prepare.assert_called_once()
