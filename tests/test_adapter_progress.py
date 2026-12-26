"""Contract checks for the compiler progress observer."""

import os
import threading
import typing as typ
from unittest import mock

import pytest
from pytest_bdd import given, scenarios, then, when

from buildlimits import heartbeat
from buildlimits.heartbeat import Heartbeat, heartbeat_seconds, report


def test_elapsed_time_and_missing_observations(progress_events) -> None:
    """A late wake emits one pulse, with no invented rank or catch-up burst."""
    now = 4.0
    beat = Heartbeat("x\n" * 200, 10.0, clock=lambda: now)
    now = 37.5
    line = beat.tick()
    assert line and "ahead" not in line and "\n" not in line and len(line) < 200, (
        "bounded single line without a fabricated rank"
    )
    assert beat.tick() is None, "no catch-up burst"
    beat.admitted()
    now += 10.0
    assert beat.tick(), "active pulse due"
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
    started = threading.Event()
    release = threading.Event()
    calls = []

    def stalled(_fd: int, data: bytes) -> typ.NoReturn:
        """Hold the writer until the adapter has tried the second pulse.

        Raises
        ------
        BrokenPipeError
            When the simulated reader closes.
        """
        calls.append(data)
        started.set()
        release.wait(5)
        raise BrokenPipeError

    with (tmp_path / "err").open("w") as stream:
        monkeypatch.setattr(heartbeat.sys, "stderr", stream)
        monkeypatch.setattr(os, "write", stalled)
        try:
            report("first")
            assert started.wait(5), "writer started"
            report("second")
            pulse = heartbeat._WRITER.thread
            assert pulse is not None, "pulse occupies the writer"
            join = pulse.join
            waits: list[float] = []

            def wait_for_pulse(timeout: float) -> None:
                """Resume the reader only once the diagnostic starts waiting."""
                waits.append(timeout)
                if resumes:
                    release.set()
                    join(timeout=5)

            with monkeypatch.context() as patch:
                patch.setattr(pulse, "join", wait_for_pulse)
                heartbeat.diagnostic("failure")
            assert len(waits) == 1 and 0 < waits[0] <= 0.05, "one bounded wait"

        finally:
            release.set()
        worker = heartbeat._WRITER.thread
        assert worker is not None, "writer started"
        worker.join(timeout=5)
        assert not worker.is_alive(), "worker slot released"
        expected = [b"first\n", b"failure\n"] if resumes else [b"first\n"]
        assert calls == expected, "only diagnostics wait for the busy writer"


scenarios("features/compiler_progress.feature")


@given("the standalone wrapper's active pulse", target_fixture="reference")
def standalone_pulse() -> str:
    """Supply the overlapping diagnostic from agent-helper-scripts #347.

    Returns
    -------
    str
        The reference pulse with its wall clock normalized.
    """
    return "[rustc-heartbeat] crate=shared_probe still compiling at 12:00:00"


@when("the adapter runs for the shared interval", target_fixture="pulse")
def adapter_pulse() -> str | None:
    """Advance the monotonic clock by the interval shared with the wrapper.

    Returns
    -------
    str | None
        The diagnostic due on the first interval.
    """
    now = 0.0
    interval = heartbeat_seconds({"RUSTC_HEARTBEAT_SECS": "0.1"})
    beat = Heartbeat("shared_probe", interval, clock=lambda: now)
    beat.admitted()
    now = 0.1
    return beat.tick()


@then("both identify the active crate without claiming queue state")
def shared_active_contract(reference: str, pulse: str | None) -> None:
    """Check only the facts observable by both producers."""
    for line in (reference, pulse):
        assert line and line.startswith("[rustc-heartbeat] "), "active prefix"
        assert "shared_probe" in line and "still compiling" in line, "active crate"
        assert "[build-limits]" not in line and "ahead" not in line, "no queue facts"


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
    assert stages.count(reason) >= 2, "record every repeated refusal"
    assert capsys.readouterr().err.count("retrying admission") == 1, "one notice"
