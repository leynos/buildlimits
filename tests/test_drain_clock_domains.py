"""Settlement duration and retry backoff retain their independently supplied clocks.

The tests exercise the real drain command and its fault-reporting path. A frozen
settlement clock must neither inflate transition durations nor expire retry gates.
"""

import dataclasses as dc

import pytest
from test_drain_release_transaction import _release_scene
from test_server_drain_ports import FakeProbe

from buildlimits import drain_faults, server_drain
from buildlimits.sccache import SccacheError


def test_failed_probe_uses_settlement_time_and_real_retry_deadline() -> None:
    """One fault interrupts the interval at settle time and gates retries at real time."""
    ledger, fakes, ports = _release_scene()
    fakes.now[0] = 100.0
    probe = FakeProbe(SccacheError("unavailable"))
    ports = dc.replace(ports, probe=probe, settlement_clock=lambda: 6.0)
    state = server_drain.DrainState(
        attempts=drain_faults.DRAIN_FAILURE_LIMIT - 1, settling_since={"g1": 0.0}
    )
    assert not server_drain.release_drained_tokens(state, ports), (
        "unknown work stays held"
    )
    restarts = [
        fields
        for event, fields in fakes.metrics.events
        if event == "server_drain_settle" and fields.get("settle_restarted")
    ]
    assert len(restarts) == 1, "the fault interrupts the interval once"
    assert restarts[0]["settle_seconds"] == pytest.approx(6.0), (
        "one clock measures settlement"
    )
    assert state.next_poll == pytest.approx(100.0 + drain_faults.DRAIN_RETRY_SECONDS), (
        "retry uses real gate time"
    )
    assert ledger.groups and not state.settling_since, (
        "the interval ends without release"
    )
    assert not server_drain.release_drained_tokens(state, ports), (
        "the retry is still gated"
    )
    assert probe.calls == 1, "frozen settle time cannot bypass backoff"
    fakes.now[0] = state.next_poll + 1.0
    assert not server_drain.release_drained_tokens(state, ports), (
        "the failed retry stays safe"
    )
    assert probe.calls == 2, "real time eventually admits the retry"
