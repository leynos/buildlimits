"""Generated timing, refusal and phase invariants for compiler progress."""

import io
import math
from unittest import mock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from buildlimits.adapter_invocation import AdmissionAttempt, BusyError, RestartingError
from buildlimits.adapter_retry import _RetryState
from buildlimits.heartbeat import (
    DEFAULT_HEARTBEAT_SECONDS,
    Heartbeat,
    ProgressWriter,
    heartbeat_seconds,
    report_transition,
)
from buildlimits.timing import Clock, RetryWait

_SETTING = st.text() | st.floats().map(str)


@given(primary=_SETTING, fallback=_SETTING)
def test_interval_precedence_and_bounds(primary: str, fallback: str) -> None:
    """Only finite positive settings participate in precedence before clamping."""
    env = {"BUILD_LIMITS_HEARTBEAT_SECS": primary, "RUSTC_HEARTBEAT_SECS": fallback}
    expected = DEFAULT_HEARTBEAT_SECONDS
    for setting in (primary, fallback):
        try:
            candidate = float(setting)
        except ValueError:
            continue
        if 0 < candidate < math.inf:
            expected = candidate
            break
    assert heartbeat_seconds(env) == pytest.approx(max(0.1, min(86400, expected))), (
        "first usable setting clamped to the supported interval"
    )


@given(delay=st.integers(0, 1000), interval=st.integers(1, 100))
def test_backoff_partition(delay: int, interval: int) -> None:
    """Binary fractions isolate missed deadlines from floating-point drift."""
    now = 0.0
    beat = Heartbeat("probe", interval / 8, clock=lambda: now)

    def advance(seconds: float) -> None:
        """Charge only positive time up to the next pulse."""
        nonlocal now
        assert 0 < seconds <= beat.timeout(), "no sleep past a deadline"
        now += seconds

    retry = RetryWait(Clock(beat.clock, advance), lambda _lo, hi: hi)
    state = _RetryState(AdmissionAttempt(200, mock.Mock()), beat, retry)
    with mock.patch.object(beat.writer, "report") as report:
        state._pause(delay / 8)
    pulses = [call for call in report.call_args_list if call.args[0] is not None]
    assert len(pulses) == delay // interval, "one pulse per elapsed interval"
    assert now == pytest.approx(delay / 8), "backoff conserves total sleep"
    assert beat.tick() is None, "no catch-up burst"


class ProgressMachine(RuleBasedStateMachine):
    """Model the queue, refusals and a single admission on an integer clock."""

    def __init__(self) -> None:
        """Start with an empty queue history and an in-memory stderr."""
        super().__init__()
        self.now = 0
        self.start = 0
        self.stream = io.TextIOWrapper(io.BytesIO())
        self.beat = Heartbeat(
            "probe", 1, lambda: self.now, writer=ProgressWriter(self.stream)
        )
        self.reasons: set[str] = set()
        self.rank: int | None = None

    @precondition(lambda self: not self.beat.running)
    @rule(ahead=st.integers(0, 500))
    def queue(self, ahead: int) -> None:
        """Supply a fresh supervisor position."""
        self.rank = ahead
        self.beat.ahead = ahead
        report_transition(self.beat, "queued")

    @precondition(lambda self: not self.beat.running)
    @rule(busy=st.booleans())
    def refusal(self, *, busy: bool) -> None:
        """Exercise actual refusal handling at an exhausted retry deadline."""
        state = _RetryState(
            AdmissionAttempt(self.now, mock.Mock()), self.beat, mock.Mock()
        )
        if busy:
            state.after_busy(BusyError("busy"))
            self.reasons.add("descriptor headroom")
        else:
            state._wait_out_restart(RestartingError("restart"))
            self.reasons.add("supervisor is restarting")
        self.rank = None

    @precondition(lambda self: not self.beat.running)
    @rule()
    def admit(self) -> None:
        """Only admission changes the phase epoch."""
        self.start = self.now
        self.rank = None
        self.beat.admitted()
        assert self.beat.tick() is None, "no immediate active pulse"

    @rule(seconds=st.integers(1, 100))
    def advance(self, seconds: int) -> None:
        """Elapsed seconds accumulate across all transitions in one phase."""
        self.now += seconds
        line = self.beat.tick()
        assert (
            line
            and f"{self.now - self.start}s"
            in line.replace("(", " ").replace(")", " ").split()
        ), "elapsed phase time"
        assert self.beat.tick() is None, "one pulse after a delayed wake"

    @invariant()
    def progress_contract(self) -> None:
        """Each retry notice appears once and stale positions never survive."""
        assert self.beat.ahead == self.rank, "rank belongs to one queue"
        output = self.stream.buffer.getvalue().decode()
        for reason in self.reasons:
            assert output.count(reason) == 1, "one notice per reason"


TestProgressMachine = ProgressMachine.TestCase
TestProgressMachine.settings = settings(max_examples=40, stateful_step_count=20)
