"""Contract checks for the compiler progress observer."""

import contextlib
import os
import threading
import typing as typ
from unittest import mock

import pytest

from buildlimits.heartbeat import (
    Heartbeat,
    ProgressWriter,
    heartbeat_seconds,
    report_transition,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.adapter_progress import Stage


@contextlib.contextmanager
def _blocked_writer(
    monkeypatch: pytest.MonkeyPatch,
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
        writer = ProgressWriter(stream)
        monkeypatch.setattr(os, "write", write)
        try:
            writer.report(first_line)
            assert started.wait(5), "pulse occupies the writer"
            yield writer, release, calls
        finally:
            release.set()
            assert writer.wait(5), "stalled writer is joined"


def test_elapsed_time_and_missing_observations(progress_events) -> None:
    """A late wake emits one pulse, with no invented rank or catch-up burst."""
    now = 4.0
    beat = Heartbeat("x\n" * 200, 10.0, clock=lambda: now)
    now = 37.5
    line = beat.take_due_line()
    assert line and "ahead" not in line and "\n" not in line and len(line) < 200, (
        "bounded single line without a fabricated rank"
    )
    assert beat.take_due_line() is None, "no catch-up burst"
    beat.admitted()
    now += 10.0
    assert beat.take_due_line(), "active pulse due"
    assert [event.seconds for event in progress_events] == [33, 10], (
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
    with _blocked_writer(monkeypatch, tmp_path, first_line="first", fails=True) as (
        writer,
        release,
        calls,
    ):
        assert not writer.report("second"), "busy writer drops the pulse"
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
            writer.diagnostic("failure")
        assert waits[0] == pytest.approx(0.05), "the pulse gets a bounded wait"
        assert len(waits) == (2 if resumes else 1), "only join a delivered diagnostic"
        assert max(waits) <= 0.05, "no unbounded joins"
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
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Keep a transition notice after a pulse writer promptly becomes free."""
    stage, detail = notice
    with _blocked_writer(monkeypatch, tmp_path, first_line="pulse", fails=False) as (
        writer,
        _release,
        calls,
    ):
        beat = Heartbeat("crate", 1.0, clock=lambda: 0.0, writer=writer)
        report_transition(beat, stage, detail)
        if stage in {"busy", "restarting"}:
            report_transition(beat, stage, detail)
        assert calls == [b"pulse\n"], "notice waits behind the active pulse"
    assert len(calls) == 2 and expected in calls[1], "one notice is delivered"


def test_a_stalled_writer_keeps_notices_bounded_and_drops_pulses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Sustained backpressure retains only the fixed notice allowance."""
    with _blocked_writer(monkeypatch, tmp_path, first_line="pulse", fails=False) as (
        writer,
        _release,
        calls,
    ):
        accepted = [
            writer.report(f"notice {number}", notice=True) for number in range(4)
        ]
        assert accepted == [True, True, True, False], "pending notices have a fixed cap"
        assert not writer.report("another pulse"), (
            "a pulse never joins the pending notices"
        )
    assert calls == [
        b"pulse\n",
        b"notice 0\n",
        b"notice 1\n",
        b"notice 2\n",
    ], "only bounded notices follow the stalled pulse"


@pytest.mark.parametrize("reason", ["busy", "restarting"])
def test_immediate_refusals_keep_waiting_pulses(
    reason: str, monkeypatch: pytest.MonkeyPatch, progress_events, capsys
) -> None:
    """Backoff alone spans several pulse deadlines despite instantly ready replies."""
    from buildlimits import adapter
    from buildlimits.timing import Clock, RetryWait

    delays: list[float] = []
    refusal = adapter.BusyError if reason == "busy" else adapter.RestartingError
    monkeypatch.setattr(
        adapter, "_request_once", mock.Mock(side_effect=refusal(reason))
    )
    env = {"BUILD_LIMITS_UNAVAILABLE_SECS": "1.1", "BUILD_LIMITS_HEARTBEAT_SECS": "0.1"}
    retry = RetryWait(
        Clock(lambda: sum(delays, 0.0), delays.append), lambda _lo, hi: hi
    )
    with pytest.raises(adapter.AdapterError):
        adapter.run(
            adapter.Invocation(["rustc"], cacheable=False, env=env), retry=retry
        )
    assert max(delays) <= 0.101, "backoff wakes at the next pulse"
    stages = [event.stage for event in progress_events]
    assert stages.count("waiting") >= 9, "pulse through backoff"
    seconds = [event.seconds for event in progress_events if event.stage == "waiting"]
    assert seconds == sorted(seconds), "no retry resets the waiting clock"
    assert seconds[-1] == 1, "the last pulse includes the full second of backoff"
    assert stages.count(reason) >= 2, "record every repeated refusal"
    assert capsys.readouterr().err.count("retrying admission") == 1, "one notice"


@pytest.mark.parametrize("ready", [True, False])
def test_due_pulse_is_independent_of_reply_readiness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, ready: bool
) -> None:
    """A continuously readable supervisor cannot starve the waiting pulse."""
    import socket

    from buildlimits.adapter_replies import next_reply
    from buildlimits.protocol import Queued, encode_reply

    now = 0.0
    writes = mock.Mock()
    monkeypatch.setattr(os, "write", writes)
    client, peer = socket.socketpair()
    with client, peer, (tmp_path / "stderr").open("w") as stream:
        writer = ProgressWriter(stream)
        beat = Heartbeat("probe", 1.0, lambda: now, writer=writer)
        now = 2.0
        expected = Queued(3) if ready else None
        if expected is not None:
            peer.sendall(encode_reply(expected))
        assert next_reply(client, beat) == expected, "ready reply is consumed"
        assert writer.wait(5), "the due pulse was offered before returning"
        writes.assert_called_once_with(
            stream.fileno(), b"[build-limits] probe: waiting for a compile slot (2s)\n"
        )


@pytest.mark.parametrize("failure", [OSError, ValueError, RuntimeError, AttributeError])
def test_unavailable_writer_reports_dropped_pulse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: type[Exception]
) -> None:
    """A failed writer start cannot report an accepted pulse."""
    monkeypatch.setattr(threading.Thread, "start", mock.Mock(side_effect=failure))
    with (tmp_path / "stderr").open("w") as stream:
        writer = ProgressWriter(stream)
        assert not writer.report("pulse"), "the failed offer is visible to the caller"
        assert writer.wait(0), "failed start leaves no unstarted thread to join"
