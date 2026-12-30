"""Verify queue and admission ordering at the adapter reply boundary.

These tests exercise the real admission loop with scripted supervisor replies.
The renderer receives immutable observations independently of phase changes.
"""

import socket
import typing as typ

from progress_test_helpers import ProgressClock

from buildlimits import adapter, protocol
from buildlimits.adapter_observation import AdmissionProgress
from buildlimits.heartbeat_writer import ProgressWriter
from buildlimits.timing import Clock, RetryWait

if typ.TYPE_CHECKING:
    import pytest


def test_queued_presentation_precedes_admitted_phase_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real framed replies retain queue facts and waiting time at admission."""
    from buildlimits.adapter_metrics import AdapterMetrics

    seen = []
    admissions = []
    original_admission = AdapterMetrics.admission

    def record_admission(summary: AdapterMetrics, timestamp: float) -> None:
        """Observe the public metric boundary and preserve its production update."""
        admissions.append((timestamp, clock.time))
        original_admission(summary, timestamp)

    monkeypatch.setattr(AdapterMetrics, "admission", record_admission)
    clock = ProgressClock()

    writer = ProgressWriter(None)
    client, server = socket.socketpair()
    with client, server:
        for reply in (
            protocol.Queued(4),
            protocol.Admitted("g1", False, "admitted"),
            protocol.Finished(protocol.Exit(0)),
        ):
            server.sendall(protocol.encode_reply(reply))
        monkeypatch.setattr(adapter, "connect", lambda *_args: client)
        monkeypatch.setattr(
            adapter.descriptors, "inheritable_descriptors", lambda **_kwargs: []
        )
        result = adapter.run(
            adapter.Invocation(
                ["rustc"], cacheable=False, env={"BUILD_LIMITS_HEARTBEAT_SECS": "100"}
            ),
            observation=adapter.RunObservation(
                presentation=adapter.Presentation(renderer=seen.append, writer=writer)
            ),
            retry=RetryWait(clock=Clock(now=clock)),
        )
    assert writer.wait(5), "observation callbacks completed"
    queued = next(event for event in seen if event.stage == "queued")
    admitted = next(event for event in seen if event.stage == "admitted")
    assert queued.ahead == 4, "queue fact retained"
    assert admitted.seconds >= queued.seconds > 0, "admission retains waiting time"
    assert seen.index(queued) < seen.index(admitted), "queue precedes admission"
    assert len(admissions) == 1, "one admission boundary is recorded"
    timestamp, observed_clock = admissions[0]
    assert timestamp == observed_clock, "metric receives the active phase timestamp"
    assert timestamp > admitted.seconds, "phase reset follows the waiting observation"
    assert result == 0, "the compiler result survives presentation"


def test_loss_view_tracks_the_invocation_writer() -> None:
    """Metrics consume the same loss snapshot without traversing composition."""
    beat = AdmissionProgress("probe", 1.0)
    read_losses = beat.loss_view()
    assert read_losses().dropped == 0, "new invocation has no losses"
    beat.report_queue(3)
    assert read_losses().dropped == 0, "silent queue observation loses no line"
    beat.presenter.writer.report("no stream")
    assert read_losses().dropped == 1, "the reader observes the single rejected line"
