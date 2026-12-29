"""Settlement duration and retry backoff retain their independently supplied clocks.

The tests exercise the real drain command and its fault-reporting path. A frozen
settlement clock must neither inflate transition durations nor expire retry gates.
"""

import dataclasses as dc
import typing as typ

import pytest
from test_drain_release_transaction import _release_scene
from test_server_drain_ports import FakeProbe

from buildlimits import drain_faults, server_drain
from buildlimits.metrics import Metrics
from buildlimits.sccache import SccacheError

if typ.TYPE_CHECKING:
    from conftest import RecordingSink


def test_failed_probe_uses_settlement_time_and_real_retry_deadline(
    metric_sink: RecordingSink,
) -> None:
    """One fault interrupts the interval at settle time and gates retries at real time."""
    ledger, fakes, ports = _release_scene()
    fakes.now[0] = 100.0
    probe = FakeProbe(SccacheError("unavailable"))
    ports = dc.replace(
        ports, probe=probe, settlement_clock=lambda: 6.0, metrics=Metrics(metric_sink)
    )
    state = server_drain.DrainState(
        attempts=drain_faults.DRAIN_FAILURE_LIMIT - 1, settling_since={"g1": 0.0}
    )
    assert not server_drain.release_drained_tokens(state, ports), (
        "unknown work stays held"
    )
    restarts = metric_sink.of_event("server_drain_settle")
    assert len(restarts) == 1, "the fault interrupts the interval once"
    assert float(restarts[0]["BUILD_LIMITS_SETTLE_SECONDS"]) == pytest.approx(6.0), (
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
