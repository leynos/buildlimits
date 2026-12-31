"""Narrow drain reporting exposes delivery outcomes without admission capabilities.

These tests construct sink-only values and verify independent attempts, explicit
rejection and unchanged readability observations. Transaction tests exercise
wire records for real token returns separately.
"""

from unittest import mock

import pytest

from buildlimits.admission_state import Counts
from buildlimits.drain_guidance import settlement_lines
from buildlimits.drain_metrics import record_load_state
from buildlimits.drain_ports import DrainReportPorts
from buildlimits.server_release import Settlement
from buildlimits.settlement_reporting import record_settlement
from buildlimits.settlement_transitions import prepare_settlement


@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.parametrize("accepted", [False, True])
def test_settlement_delivery_reports_acceptance_and_attempts_both_sinks(
    raises: bool,
    accepted: bool,
) -> None:
    """Rejected metrics still allow an independent journal delivery."""
    metric = mock.Mock(
        return_value=accepted, side_effect=ValueError("closed") if raises else None
    )
    journal = mock.Mock()
    ports = DrainReportPorts(
        mock.Mock(emit=metric), mock.Mock(write=journal), "sccache"
    )
    report = prepare_settlement({}, now=0.0, selection=Settlement((), {"g1": 0.0}))
    result = record_settlement(
        ports, report, settlement_lines(report, ports.cache_name)
    )
    assert result is (accepted and not raises), "delivery reports sink acceptance"
    metric.assert_called_once()
    journal.assert_called_once()


def test_readability_delivery_reports_rejection_without_replaying() -> None:
    """Rejected diagnostics are discarded; the command owns state assignment."""
    metrics = mock.Mock()
    metrics.emit.return_value = False
    counts = Counts(0, 0, 0, 0, 0, 2, 0)
    assert not record_load_state(
        metrics, lambda: counts, was_unknown=False, unknown=True
    ), "report sink rejection"
    assert record_load_state(metrics, lambda: counts, was_unknown=True, unknown=True), (
        "unchanged observation needs no delivery"
    )
    metrics.emit.assert_called_once()
