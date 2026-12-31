"""Settlement diagnostics follow transitions, independently of token returns.

It verifies that server_drain reports through settlement_reporting,
including interrupted waits, committed releases and independent sink failures.
"""

import dataclasses as dc
import typing as typ

import pytest
from broken_stream import broken_stream
from test_drain_release_transaction import _release_scene, _settling_scene
from test_server_drain_ports import FakeLedger, FakeProbe, Fakes, _drained

from buildlimits.cache_backend import DrainObservation
from buildlimits.effects import ReturnToken
from buildlimits.journal_priority import Priority
from buildlimits.sccache import SccacheError
from buildlimits.server_drain import DrainState, release_drained_tokens

if typ.TYPE_CHECKING:
    from conftest import RecordingSink

    from buildlimits.metrics import Metrics


@pytest.mark.parametrize(
    "interrupt", [SccacheError("secret"), DrainObservation(1, is_verified_empty=False)]
)
def test_settle_transitions(interrupt: SccacheError | DrainObservation) -> None:
    """A failed or disqualifying reading interrupts the run exactly once."""
    fakes = Fakes(now=[0.0])
    state = DrainState()
    idle = DrainObservation(0, is_verified_empty=False)
    probe = FakeProbe(idle)
    ports = fakes.ports(probe, FakeLedger({"private": _drained("private", b"a")}))
    for instant, reading in [(0, idle), (1, idle), (2, interrupt), (40, idle)]:
        fakes.now[0] = float(instant)
        probe.outcome = reading
        assert not release_drained_tokens(state, ports), "the surplus has yet to settle"
    fakes.now[0] = 46.0
    assert release_drained_tokens(state, ports) == [ReturnToken(b"a")], "stable surplus"
    records = [
        fields
        for event, fields in fakes.metrics.events
        if event == "server_drain_settle"
    ]
    reason = "failed" if isinstance(interrupt, SccacheError) else "unselected"
    expected = [
        ("started", 0, 1, "selected"),
        ("restarted", 2, 0, reason),
        ("started", 0, 1, "selected"),
        ("released", 6, 0, "settled"),
    ]
    assert records == [
        {
            f"settle_{operation}": 1,
            "settle_seconds": elapsed,
            "settling": current,
            "settle_reason": cause,
        }
        for operation, elapsed, current, cause in expected
    ], "one increment per transition with no group labels"
    assert fakes.metrics.events[-1][1]["settle_seconds"] == pytest.approx(6.0), (
        "release explains delay"
    )
    lines = [
        line
        for line, priority in zip(
            fakes.journal.lines, fakes.journal.priorities, strict=True
        )
        if priority == Priority.INFO and line.startswith("settle_")
    ]
    assert lines == [
        f"settle_{operation} cache_name=sccache groups=1 elapsed_seconds={elapsed}.000 "
        f"settling={current} reason={cause}"
        for operation, elapsed, current, cause in expected
    ], "only bounded aggregate lines reach the settle journal"


def test_failed_telemetry_preserves_the_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Broken sinks cannot lose the effect after the ledger has released it."""
    fakes = Fakes(now=[0.0])
    monkeypatch.setattr(type(fakes.metrics), "emit", broken_stream().write)
    monkeypatch.setattr(type(fakes.journal), "write", broken_stream().write)
    state = DrainState()
    ports = fakes.ports(
        FakeProbe(DrainObservation(0, is_verified_empty=False)),
        FakeLedger({"g1": _drained("g1", b"a")}),
    )
    assert not release_drained_tokens(state, ports), "the first reading starts the wait"
    fakes.now[0] = 6.0
    assert release_drained_tokens(state, ports) == [ReturnToken(b"a")], (
        "return survives"
    )
    assert fakes.age.resets == 1, "the release resets the retained age"


def test_settle_batch_uses_fixed_metric_fields(
    metrics: Metrics, metric_sink: RecordingSink
) -> None:
    """The real emitter accepts one aggregate increment for two waiting groups."""
    ledger = FakeLedger({
        name: _drained(name, token) for name, token in [("g1", b"a"), ("g2", b"b")]
    })
    probe = FakeProbe(DrainObservation(0, is_verified_empty=False))
    ports = dc.replace(Fakes(now=[0.0]).ports(probe, ledger), metrics=metrics)
    state = DrainState()
    release_drained_tokens(state, ports)
    [record] = metric_sink.records
    assert record["BUILD_LIMITS_EVENT"] == "server_drain_settle", "fixed event"
    assert record["BUILD_LIMITS_SETTLE_STARTED"] == "2", "both groups counted"
    assert record["BUILD_LIMITS_SETTLE_SECONDS"] == "0.000", "fresh waits"
    assert record["BUILD_LIMITS_SETTLING"] == "2", "both groups now waiting"
    probe.outcome = DrainObservation(1, is_verified_empty=False)
    release_drained_tokens(state, ports)
    partial = metric_sink.records[-1]
    assert partial["BUILD_LIMITS_SETTLING"] == "1", "one group continues waiting"
    assert partial["BUILD_LIMITS_SETTLE_REASON"] == "unselected", "loss of coverage"


@pytest.mark.parametrize("prior_wait", [False, True])
def test_verified_release_reports_proof(prior_wait: bool) -> None:
    """A stopped cache can return a token without waiting for a settled surplus."""
    if prior_wait:
        _ledger, fakes, ports, state = _settling_scene()
    else:
        _ledger, fakes, ports = _release_scene()
        state = DrainState()
    fakes.now[0] = 1.0
    stopped = FakeProbe(DrainObservation(0, is_verified_empty=True))
    effects = release_drained_tokens(state, dc.replace(ports, probe=stopped))
    assert effects == [ReturnToken(b"a")], "immediate return"
    event, fields = fakes.metrics.events[-1]
    assert event == "server_drain_released", "the return records its proof"
    assert fields["settle_reason"] == "verified_empty", "no live wait required"
    assert fields["settling"] == 0, "nothing remains settling"
    assert fields["settle_seconds"] == pytest.approx(1.0 if prior_wait else 0.0), (
        "actual delay"
    )
    assert "verified stopped and empty" in fakes.journal.lines[-1], "journal proof"
    if prior_wait:
        assert "reason=verified_empty" in fakes.journal.lines[-2], "wait ended early"


def test_slow_probe_cannot_backdate_a_surplus() -> None:
    """Manager latency before the first observation earns no settlement time."""
    fakes = Fakes(now=[0.0])

    class SlowFirstProbe(FakeProbe):
        """Spend two seconds obtaining the first reading."""

        def drain_observation(self) -> DrainObservation:
            """Advance the clock before returning the initial surplus."""
            if not self.calls:
                fakes.now[0] += 2.0
            return super().drain_observation()

    probe = SlowFirstProbe(DrainObservation(0, is_verified_empty=False))
    ports = fakes.ports(probe, FakeLedger({"private": _drained("private", b"a")}))
    state = DrainState()
    assert not release_drained_tokens(state, ports), "the first surplus starts a run"
    fakes.now[0] = 5.0
    assert not release_drained_tokens(state, ports), "only three seconds observed"
    fakes.now[0] = 7.0
    assert release_drained_tokens(state, ports) == [ReturnToken(b"a")], "five seconds"
    durations = [
        fields["settle_seconds"]
        for event, fields in fakes.metrics.events
        if event == "server_drain_settle"
    ]
    assert durations == [0, 5], "telemetry uses the same observation times"
