"""Guard unavailable-supervisor retries and observational loss access."""

import dataclasses
import io
import socket
from functools import partial
from pathlib import Path
from unittest import mock

import pytest
from cache_unit_fake import FakeClock
from hypothesis import given
from hypothesis import strategies as st
from test_adapter_metrics import _connected_adapter

from buildlimits import adapter
from buildlimits.adapter_observation import AdmissionProgress, ProgressPresenter
from buildlimits.heartbeat_writer import ProgressWriter
from buildlimits.progress_loss import LossCause, LossLedger
from buildlimits.protocol import Queued, Refused, encode_reply
from buildlimits.timing import Clock, RetryWait


@pytest.mark.parametrize("timeout", [0.01, 0.3, 10.0])
def test_failed_socket_creation_pulses_before_bounded_sleep(timeout: float) -> None:
    """Every unavailable attempt reports before its bounded transport pause."""
    now = [0.0]
    calls: list[tuple[str, float]] = []

    def sleep(delay: float) -> None:
        """Record each wait and advance the connection clock."""
        calls.append(("sleep", delay))
        now[0] += delay

    dialler = adapter.Dialler(
        make_socket=mock.Mock(side_effect=OSError("unavailable")),
        sleep=sleep,
    )
    with pytest.raises(adapter.AdapterError, match="unavailable"):
        adapter.connect(
            Path("/missing"),
            2.0,
            adapter.WaitTiming(
                lambda: now[0],
                lambda: timeout,
                lambda: calls.append(("pulse", now[0])),
            ),
            dialler,
        )
    assert calls, "at least one unavailable attempt is exercised"
    elapsed = 0.0
    for pulse, sleep_call in zip(calls[::2], calls[1::2], strict=True):
        assert pulse == ("pulse", elapsed), "observe before every pause"
        assert sleep_call[0] == "sleep", "sleep follows the pulse"
        assert sleep_call[1] == pytest.approx(
            min(2.0 - elapsed, 1.0, max(0.05, timeout))
        ), "bound each retry by the deadline and pulse interval"
        elapsed += sleep_call[1]


def test_unavailable_supervisor_uses_injected_writer(progress_writer, capfd) -> None:
    """A transport retry publishes the reason through the invocation writer."""
    now = [1.0]
    beat = AdmissionProgress(
        "probe", 1.0, lambda: now[0], presenter=ProgressPresenter(progress_writer)
    )
    now[0] = 2.0
    dialler = adapter.Dialler(
        make_socket=mock.Mock(side_effect=OSError("unavailable")),
        sleep=lambda delay: now.__setitem__(0, now[0] + delay),
    )
    with pytest.raises(adapter.AdapterError):
        adapter.connect(
            Path("/missing"),
            3.0,
            adapter.WaitTiming(
                lambda: now[0],
                lambda: 10.0,
                lambda: beat.pulse("the build-limits supervisor", show_position=False),
            ),
            dialler,
        )
    assert progress_writer.wait(5), "accepted diagnostic finishes"
    assert "waiting for the build-limits supervisor" in capfd.readouterr().err, (
        "identify the transport wait"
    )


def test_loss_queries_never_publish() -> None:
    """All three loss accessors observe without scheduling a delivery."""
    stream = io.StringIO()
    writer = ProgressWriter(stream)
    presenter = ProgressPresenter(writer)
    beat = AdmissionProgress("probe", 1, presenter=presenter)
    with (
        mock.patch.object(writer, "report") as report,
        mock.patch.object(writer, "render") as render,
    ):
        assert writer.dropped == 0, "initial count"
        assert writer.loss_summary.dropped == 0, "initial summary"
        assert beat.loss_view()().dropped == 0, "initial read port"
    report.assert_not_called()
    render.assert_not_called()
    assert not stream.getvalue(), "queries emit nothing"


@given(
    st.lists(st.sampled_from(list(LossCause)), max_size=100),
    st.integers(min_value=1, max_value=20),
)
def test_loss_counts_saturate_and_break_ties_by_declaration(events, ceiling) -> None:
    """Generated deliveries remain monotonic with a bounded dominant cause."""
    ledger = LossLedger()
    expected = dict.fromkeys(LossCause, 0)
    with mock.patch("buildlimits.progress_loss.MAX_COUNTER", ceiling):
        for total, cause in enumerate(events, 1):
            previous = ledger.snapshot()
            ledger.record(cause)
            expected[cause] = min(ceiling, expected[cause] + 1)
            assert ledger.snapshot() == expected, "saturate only the recorded cause"
            assert all(expected[key] >= previous[key] for key in LossCause), (
                "counts never decrease"
            )
            assert ledger.summary.dropped == min(ceiling, total), "total saturates"
            assert ledger.summary.dominant_cause is max(
                LossCause, key=expected.__getitem__
            ), "declaration order breaks ties"


def test_adapter_connection_wait_hides_previous_queue_position(
    monkeypatch: pytest.MonkeyPatch, progress_writer, capfd
) -> None:
    """The actual retry orchestration wires unavailable waits without stale rank."""
    clock = FakeClock()
    connect = adapter.connect
    attempts = []

    def synchronized_sleep(delay: float) -> None:
        """Let the real writer drain before the fake clock skips a pulse interval."""
        assert progress_writer.wait(5), "the previous diagnostic completed"
        clock.advance(delay)

    client, server = _connected_adapter(monkeypatch)
    with client, server:
        server.sendall(encode_reply(Queued(9)))
        server.sendall(encode_reply(Refused("restarting", "retry")))

        def dial(
            path: Path,
            deadline: float,
            timing: adapter.WaitTiming,
            dialler: adapter.Dialler,
        ) -> socket.socket:
            """Serve queued replies once, then use the real connection loop."""
            attempts.append(path)
            if len(attempts) == 1:
                return client
            return connect(
                path,
                deadline,
                timing,
                dataclasses.replace(
                    dialler,
                    make_socket=mock.Mock(side_effect=OSError("unavailable")),
                    sleep=synchronized_sleep,
                ),
            )

        monkeypatch.setattr(adapter, "connect", dial)
        with pytest.raises(adapter.AdapterError, match="unavailable"):
            adapter.run(
                adapter.Invocation(
                    ["rustc"],
                    cacheable=False,
                    env={
                        "BUILD_LIMITS_HEARTBEAT_SECS": "1",
                        "BUILD_LIMITS_UNAVAILABLE_SECS": "3",
                    },
                ),
                observation=adapter.RunObservation(
                    presentation=adapter.Presentation(writer=progress_writer)
                ),
                retry=RetryWait(
                    clock=Clock(now=lambda: clock.time, sleep=synchronized_sleep)
                ),
            )
    assert len(attempts) >= 2, "queued admission reached an unavailable retry"
    assert progress_writer.wait(5), "accepted output drains"
    lines = capfd.readouterr().err.splitlines()
    waits = [
        line for line in lines if "waiting for the build-limits supervisor" in line
    ]
    assert waits, "the adapter supplied the unavailable-supervisor pulse"
    assert all("ahead" not in line for line in waits), "old queue rank is hidden"


def test_wait_timing_requires_an_explicit_observer() -> None:
    """Connection timing cannot silently discard unavailable-supervisor pulses."""
    with pytest.raises(TypeError):
        partial(adapter.WaitTiming, lambda: 0.0, lambda: 1.0)()
