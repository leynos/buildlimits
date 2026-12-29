"""Check the adapter observer and ADR 023 stderr contract at the writer boundary.

Exercise the presenter with a controlled stream and verify pulse timing against
scripted admission replies without launching a real compiler.
"""

import contextlib
import threading
import typing as typ
from unittest import mock

import pytest

from buildlimits.adapter_observation import AdmissionProgress, ProgressPresenter
from buildlimits.adapter_progress import ProgressEvent, render
from buildlimits.heartbeat import Heartbeat
from buildlimits.heartbeat_config import heartbeat_seconds
from buildlimits.heartbeat_writer import Delivery, ProgressWriter
from buildlimits.progress_loss import LossCause

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from syrupy.assertion import SnapshotAssertion

    from buildlimits.adapter_progress import Stage


@contextlib.contextmanager
def _blocked_writer(
    tmp_path: Path,
    *,
    first_line: str,
    fails: bool,
) -> cabc.Generator[tuple[ProgressWriter, threading.Event, list[bytes]]]:
    """Hold one heartbeat write until the test releases it.

    The context manager releases and joins the writer even when an assertion
    fails, so a backpressure regression cannot leave a daemon thread behind.
    """
    started = threading.Event()
    release = threading.Event()
    calls = []

    def write(_fd: int, data: bytes) -> int:
        """Record each offered line while the first write is stalled."""
        calls.append(data)
        started.set()
        assert release.wait(5), "test releases the stalled writer"
        if fails:
            raise BrokenPipeError
        return len(data)

    with (tmp_path / "err").open("w") as stream:
        writer = ProgressWriter(stream, write=write)
        try:
            writer.report(first_line)
            assert started.wait(5), "pulse occupies the writer"
            yield writer, release, calls
        finally:
            release.set()
            assert writer.wait(5), "stalled writer is joined"


def test_elapsed_time_and_missing_observations() -> None:
    """A late wake emits one pulse, with no invented rank or catch-up burst."""
    now = 4.0
    beat = Heartbeat("x\n" * 200, 10.0, clock=lambda: now)
    now = 37.5
    waiting = beat.take_due_event()
    assert waiting, "waiting pulse due"
    line = render(waiting)
    assert line and "ahead" not in line and "\n" not in line and len(line) < 200, (
        "bounded single line without a fabricated rank"
    )
    assert beat.take_due_event() is None, "no catch-up burst"
    beat.admitted()
    now += 10.0
    active = beat.take_due_event()
    assert active, "active pulse due"
    assert [waiting.seconds, active.seconds] == [33, 10], (
        "admission resets elapsed time"
    )


@pytest.mark.parametrize(("setting", "expected"), [("1e-300", 0.1), ("1e300", 86400)])
def test_extreme_intervals_are_bounded(setting: str, expected: float) -> None:
    """Neither busy polling nor a platform timeout overflow is possible."""
    assert heartbeat_seconds({"BUILD_LIMITS_HEARTBEAT_SECS": setting}) == expected, (
        "safe polling interval"
    )


@pytest.mark.parametrize("resumes", [True, False])
def test_stalled_reader_drops_second_pulse(
    monkeypatch: pytest.MonkeyPatch, tmp_path, *, resumes: bool
) -> None:
    """Only one writer can block and a failed sink relinquishes its slot."""
    with _blocked_writer(tmp_path, first_line="first", fails=True) as (
        writer,
        release,
        calls,
    ):
        assert writer.report("second") is Delivery.DROPPED, (
            "busy writer drops the pulse"
        )
        wait = writer.wait
        waits: list[float] = []

        def wait_for_pulse(timeout: float) -> bool:
            """Resume the reader only once the diagnostic starts waiting."""
            waits.append(timeout)
            if resumes:
                release.set()
                return wait(5)
            return False

        with monkeypatch.context() as patch:
            patch.setattr(writer, "wait", wait_for_pulse)
            times = iter((1.0, 1.03))
            result = writer.diagnostic("failure", clock=lambda: next(times))
        assert result is (Delivery.ACCEPTED if resumes else Delivery.DROPPED), (
            "submission outcome"
        )
        assert waits == pytest.approx([0.05, 0.02] if resumes else [0.05]), (
            "one shared deadline"
        )
        assert writer.losses[LossCause.DIAGNOSTIC_BUDGET] == int(not resumes), (
            "only a pre-submission timeout loses a terminal diagnostic"
        )
        expected = [b"first\n", b"failure\n"] if resumes else [b"first\n"]
        assert calls == expected, "only diagnostics wait for the busy writer"


@pytest.mark.parametrize(
    ("notice", "expected"),
    [
        (("busy", None), b"waiting for descriptor headroom"),
        (("restarting", None), b"supervisor is restarting"),
        (("admitted", "running without cache"), b"running without cache"),
    ],
    ids=["busy-retry", "restart-retry", "uncached-admission"],
)
def test_one_time_notice_waits_behind_a_briefly_busy_pulse(
    notice: tuple[Stage, str | None],
    expected: bytes,
    tmp_path: Path,
) -> None:
    """Keep a transition notice after a pulse writer promptly becomes free."""
    stage, detail = notice
    with _blocked_writer(tmp_path, first_line="pulse", fails=False) as (
        writer,
        _release,
        calls,
    ):
        presenter = ProgressPresenter(writer)
        event = ProgressEvent(stage, "crate", 0, detail=detail)
        presenter.present(event, notice=True)
        if stage in {"busy", "restarting"}:
            presenter.present(event, notice=True)
        assert calls == [b"pulse\n"], "notice waits behind the active pulse"
    assert len(calls) == 2 and expected in calls[1], "one notice is delivered"


@pytest.mark.parametrize("stage", ["busy", "restarting"])
def test_rejected_transition_notice_can_retry_and_then_deduplicate(
    stage: Stage, tmp_path: Path
) -> None:
    """A refused notice stays retryable until one writer offer is accepted."""
    event = ProgressEvent(stage, "crate", 0)
    notice_line = render(event)
    assert notice_line, "both refusal transitions render a notice"

    with _blocked_writer(tmp_path, first_line="pulse", fails=False) as (
        writer,
        release,
        calls,
    ):
        accepted = [
            writer.report(f"queued notice {number}", notice=True) for number in range(3)
        ]
        assert accepted == [Delivery.ACCEPTED] * 3, "the bounded notice queue is full"

        presenter = ProgressPresenter(writer)
        presenter.present(event, notice=True)
        assert writer.dropped == 1, "the full queue rejects the refusal notice"
        assert stage not in presenter.announced, "rejected notice remains retryable"

        release.set()
        assert writer.wait(5), "the existing queue drains before retry"
        presenter.present(event, notice=True)
        assert stage in presenter.announced, "accepted retry is remembered"
        assert writer.wait(5), "the retry is written"

        presenter.present(event, notice=True)
        assert writer.wait(5), "a duplicate offer does not retain a worker"
        assert writer.dropped == 1, "the duplicate is suppressed before the writer"
        assert calls.count(f"{notice_line}\n".encode()) == 1, "one notice is delivered"


def test_a_stalled_writer_keeps_notices_bounded_and_drops_pulses(
    tmp_path: Path,
) -> None:
    """Sustained backpressure retains only the fixed notice allowance."""
    with _blocked_writer(tmp_path, first_line="pulse", fails=False) as (
        writer,
        _release,
        calls,
    ):
        accepted = [
            writer.report(f"notice {number}", notice=True) for number in range(4)
        ]
        assert accepted == [Delivery.ACCEPTED] * 3 + [Delivery.DROPPED], (
            "pending notices have a fixed cap"
        )
        assert writer.report("another pulse") is Delivery.DROPPED, (
            "a pulse never joins the pending notices"
        )
    assert writer.dropped == 2, "one excess notice and one rejected pulse"
    assert calls == [
        b"pulse\n",
        b"notice 0\n",
        b"notice 1\n",
        b"notice 2\n",
    ], "only bounded notices follow the stalled pulse"


@pytest.mark.parametrize("reason", ["busy", "restarting"])
def test_immediate_refusals_keep_waiting_pulses(
    reason: str,
    progress_events,
    capfd,
    progress_writer,
) -> None:
    """Backoff alone spans several pulse deadlines despite instantly ready replies."""
    from buildlimits import adapter
    from buildlimits.timing import Clock, RetryWait

    delays: list[float] = []
    refusal = adapter.BusyError if reason == "busy" else adapter.RestartingError
    env = {"BUILD_LIMITS_UNAVAILABLE_SECS": "1.1", "BUILD_LIMITS_HEARTBEAT_SECS": "0.1"}

    def synchronized_sleep(delay: float) -> None:
        """Drain the last callback before advancing the synthetic clock."""
        assert progress_writer.wait(5), "previous callback completed"
        delays.append(delay)

    retry = RetryWait(
        Clock(lambda: sum(delays, 0.0), synchronized_sleep), lambda _lo, hi: hi
    )
    with (
        mock.patch.object(adapter, "_request_once", side_effect=refusal(reason)),
        pytest.raises(adapter.AdapterError),
    ):
        adapter.run(
            adapter.Invocation(
                ["rustc"],
                cacheable=False,
                env=env,
                writer=progress_writer,
                renderer=progress_events.render,
            ),
            retry=retry,
        )
    assert max(delays) <= 0.101, "backoff wakes at the next pulse"
    assert progress_writer.wait(5), "all accepted observations completed"
    stages = [event.stage for event in progress_events]
    assert stages.count("waiting") >= 9, "pulse through backoff"
    seconds = [event.seconds for event in progress_events if event.stage == "waiting"]
    assert seconds == sorted(seconds), "no retry resets the waiting clock"
    assert seconds[-1] == 1, "the last pulse includes the full second of backoff"
    assert stages.count(reason) == 1, "accepted refusal notice is deduplicated"
    assert progress_writer.wait(5), "notice delivered"
    assert capfd.readouterr().err.count("retrying admission") == 1, "one notice"


@pytest.mark.parametrize("ready", [True, False])
def test_due_pulse_is_independent_of_reply_readiness(
    tmp_path: Path, *, ready: bool
) -> None:
    """A continuously readable supervisor cannot starve the waiting pulse."""
    import socket

    from buildlimits.adapter import Progress, WaitTiming, _next_reply, _reply_or_restart
    from buildlimits.protocol import Queued, Reply, encode_reply

    now = 0.0
    writes = mock.Mock()
    client, peer = socket.socketpair()
    with client, peer, (tmp_path / "stderr").open("w") as stream:
        writer = ProgressWriter(stream, write=writes)
        beat = AdmissionProgress(
            "probe", 1.0, lambda: now, presenter=ProgressPresenter(writer)
        )
        now = 2.0
        expected = Queued(3) if ready else None
        if expected is not None:
            peer.sendall(encode_reply(expected))

        def receive() -> Reply | None:
            """Poll the socket using only the supplied timing functions."""
            return _next_reply(
                client, WaitTiming(beat.schedule.clock, beat.schedule.timeout)
            )

        assert _reply_or_restart(receive, Progress(), beat.pulse) == expected, (
            "the adapter wait boundary consumes a ready reply"
        )
        assert writer.wait(5), "the due pulse was offered before returning"
        writes.assert_called_once_with(
            stream.fileno(), b"[build-limits] probe: waiting for a compile slot (2s)\n"
        )


@pytest.mark.parametrize("failure", [OSError, ValueError, RuntimeError, AttributeError])
def test_unavailable_writer_reports_dropped_pulse(
    tmp_path: Path, failure: type[Exception]
) -> None:
    """A failed writer start cannot report an accepted pulse."""
    start = mock.Mock(side_effect=failure)
    with (tmp_path / "stderr").open("w") as stream:
        writer = ProgressWriter(stream, thread_starter=start)
        assert writer.report("pulse") is Delivery.DROPPED, (
            "the failed offer is visible to the caller"
        )
        assert writer.wait(0), "failed start leaves no unstarted thread to join"
        assert writer.losses[LossCause.THREAD_START_FAILURE] == 1, (
            "the failed offer records its bounded cause"
        )
    start.assert_called_once()


def test_observation_and_rendering_do_not_write(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Only explicit dispatch can publish a progress observation."""
    from buildlimits.adapter_progress import ProgressEvent

    beat = Heartbeat("probe", 1.0, clock=lambda: 0.0)
    event = beat.observe("busy")
    assert isinstance(event, ProgressEvent), "the scheduler returns a fact"
    assert render(event), "the refusal has a human-readable notice"
    assert capfd.readouterr() == ("", ""), "queries leave both compiler streams silent"


def test_explicit_delivery_sink(tmp_path: Path) -> None:
    """The writer delivers one encoded pulse through its injected sink."""
    sink = mock.Mock()
    with (tmp_path / "err").open("w") as stream:
        writer = ProgressWriter(stream, write=sink)
        writer.report("probe")
        assert writer.wait(5), "the delivery worker finished"
        sink.assert_called_once_with(stream.fileno(), b"probe\n")


def test_progress_vocabulary(snapshot: SnapshotAssertion) -> None:
    """Only operator-visible stages render a line, with a known queue rank."""
    events = (
        ProgressEvent("waiting", "demo", 45, ahead=0, detail="a compile slot"),
        ProgressEvent("restarting", "demo", 45),
        ProgressEvent("busy", "demo", 45),
        ProgressEvent("admitted", "demo", 0, detail="cache unavailable"),
        ProgressEvent("active", "demo", 45),
    )
    lines = {event.stage: render(event) for event in events}
    assert "0 ahead" in (lines["waiting"] or ""), "zero is a known position"
    assert all(lines.values()), "each visible stage produces a line"
    assert render(ProgressEvent("finished", "demo", 45)) is None, "silent exit"
    assert lines == snapshot, "operator-facing prefixes and notices are stable"


def test_admission_state_has_no_output_dependency() -> None:
    """Admission observations return facts without constructing a writer."""
    from buildlimits.heartbeat import Heartbeat

    now = 0.0
    state = Heartbeat("probe", 1.0, lambda: now)
    queued = state.record_queue_event(4)
    assert queued.stage == "queued" and queued.ahead == 4, "observed position"
    refused = state.record_queue_event("busy")
    assert refused.stage == "busy" and refused.ahead is None, "refusal leaves queue"
    assert state.ahead is None, "stale position cleared"
    now = 2.0
    pulse = state.take_due_event()
    assert pulse is not None and pulse.stage == "waiting", "due event remains data"
    assert state.take_due_event() is None, "one observation consumes the deadline"
