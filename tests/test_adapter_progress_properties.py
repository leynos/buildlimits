"""Check timing, rendering, refusal and delivery invariants for compiler progress.

Hypothesis exercises interval precedence, backoff partitions, lifecycle sequences,
rendered label sanitization and the bounded queue for pending stderr notices.
These properties describe the human-readable progress contract in ADR 023.
"""

import math
import sys
from threading import Event

from hypothesis import example, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from buildlimits.adapter_observation import (
    AdmissionProgress,
    ProgressPresenter,
)
from buildlimits.adapter_pacing import paced_sleep
from buildlimits.adapter_progress import ProgressEvent, render
from buildlimits.heartbeat_config import DEFAULT_HEARTBEAT_SECONDS, heartbeat_seconds
from buildlimits.heartbeat_writer import MAX_PENDING_NOTICES, Delivery, ProgressWriter


class RecordingWriter(ProgressWriter):
    """Collect schedule offers independently of the transport's drop policy."""

    def __init__(self) -> None:
        """Record all offered lines synchronously."""
        super().__init__(None)
        self.lines: list[str] = []

    def report(self, line: str | None, *, notice: bool = False) -> Delivery:
        """Accept each scheduled pulse and one-time notice.

        Returns
        -------
        Delivery
            Submission status for the adapter's notice policy.
        """
        if line is None:
            return Delivery.DROPPED
        self.lines.append(line)
        return Delivery.ACCEPTED


_SETTING = st.text() | st.floats().map(str)


@example(label="x" * 129)
@given(label=st.text(max_size=256))
def test_render_sanitizes_and_truncates_labels(label: str) -> None:
    """Rendered labels are printable and contain only the first 128 characters."""
    line = render(ProgressEvent("active", label, 0))
    assert line is not None, "active progress always renders a line"
    prefix = "[rustc-heartbeat] "
    suffix = ": still compiling after 0s"
    assert line.startswith(prefix) and line.endswith(suffix), "stage framing remains"
    rendered_label = line[len(prefix) : -len(suffix)]
    expected_label = "".join(
        character if character.isprintable() else "?" for character in label[:128]
    )
    assert len(rendered_label) <= 128, "the rendered label is bounded"
    assert all(character.isprintable() for character in rendered_label), (
        "non-printable input is replaced"
    )
    assert rendered_label == expected_label, "only the bounded input prefix is used"


@given(notices=st.lists(st.booleans(), max_size=30))
@example(notices=[False, True, True, False, True, True])
def test_pending_notices_stay_within_the_writer_bound(notices: list[bool]) -> None:
    """Only the bounded set of notices waits behind a blocked stderr write."""
    write_started = Event()
    release_write = Event()
    writes: list[bytes] = []

    def blocked_write(_fd: int, payload: bytes) -> int:
        """Hold the first write until the randomized offers are submitted."""
        writes.append(payload)
        if len(writes) == 1:
            write_started.set()
            assert release_write.wait(5), "the test releases the blocked writer"
        return len(payload)

    writer = ProgressWriter(sys.stderr, write=blocked_write)
    accepted_notices: list[str] = []
    try:
        assert writer.report("blocking", notice=True) is Delivery.ACCEPTED, (
            "the first write starts"
        )
        assert write_started.wait(5), "the first write is blocked"
        for index, is_notice in enumerate(notices):
            line = f"line-{index}"
            can_queue_notice = is_notice and len(accepted_notices) < MAX_PENDING_NOTICES
            expected = Delivery.ACCEPTED if can_queue_notice else Delivery.DROPPED
            assert writer.report(line, notice=is_notice) is expected, (
                "notice offers respect the bounded queue"
            )
            if can_queue_notice:
                accepted_notices.append(line)
    finally:
        release_write.set()
        assert writer.wait(5), "the worker drains after release"

    delivered = [payload.decode("utf-8").removesuffix("\n") for payload in writes]
    assert delivered == ["blocking", *accepted_notices], (
        "only queued notices follow the blocked write"
    )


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
    assert math.isclose(heartbeat_seconds(env), max(0.1, min(86400, expected))), (
        "first usable setting clamped to the supported interval"
    )


@given(delay=st.integers(0, 1000), interval=st.integers(1, 100))
def test_backoff_partition(delay: int, interval: int) -> None:
    """Binary fractions isolate missed deadlines from floating-point drift."""
    now = 0.0
    sink = RecordingWriter()
    beat = AdmissionProgress(
        "probe", interval / 8, clock=lambda: now, presenter=ProgressPresenter(sink)
    )

    def advance(seconds: float) -> None:
        """Charge only positive time up to the next pulse."""
        nonlocal now
        assert 0 < seconds <= beat.schedule.timeout(), "no sleep past a deadline"
        now += seconds

    paced_sleep(beat, advance, delay / 8)
    pulses = sink.lines
    assert len(pulses) == delay // interval, "one pulse per elapsed interval"
    assert math.isclose(now, delay / 8), "backoff conserves total sleep"
    assert beat.schedule.take_due_event() is None, "no catch-up burst"


class ProgressMachine(RuleBasedStateMachine):
    """Model the queue, refusals and a single admission on an integer clock."""

    def __init__(self) -> None:
        """Start with an empty queue history and an in-memory stderr."""
        super().__init__()
        self.now = 0
        self.start = 0
        self.sink = RecordingWriter()
        self.beat = AdmissionProgress(
            "probe", 1, lambda: self.now, presenter=ProgressPresenter(self.sink)
        )
        self.reasons: set[str] = set()
        self.rank: int | None = None

    @precondition(lambda self: not self.beat.schedule.running)
    @rule(ahead=st.integers(0, 500))
    def queue(self, ahead: int) -> None:
        """Supply a fresh supervisor position."""
        self.rank = ahead
        self.beat.presenter.present(
            self.beat.schedule.record_queue_event(ahead), notice=True
        )

    @precondition(lambda self: not self.beat.schedule.running)
    @rule(busy=st.booleans())
    def refusal(self, *, busy: bool) -> None:
        """Refusal clears rank before reporting a one-time notice."""
        self.beat.presenter.present(
            self.beat.schedule.record_queue_event("busy" if busy else "restarting"),
            notice=True,
        )
        self.reasons.add("descriptor headroom" if busy else "supervisor is restarting")
        self.rank = None

    @precondition(lambda self: not self.beat.schedule.running)
    @rule()
    def admit(self) -> None:
        """Only admission changes the phase epoch."""
        self.start = self.now
        self.rank = None
        self.beat.schedule.admitted()
        assert self.beat.schedule.take_due_event() is None, "no immediate active pulse"

    @rule(seconds=st.integers(1, 100))
    def advance(self, seconds: int) -> None:
        """Elapsed seconds accumulate across all transitions in one phase."""
        self.now += seconds
        event = self.beat.schedule.take_due_event()
        assert event and event.seconds == self.now - self.start, "elapsed phase time"
        assert self.beat.schedule.take_due_event() is None, (
            "one pulse after a delayed wake"
        )

    @invariant()
    def progress_contract(self) -> None:
        """Each retry notice appears once and stale positions never survive."""
        assert self.beat.schedule.ahead == self.rank, "rank belongs to one queue"
        output = "\n".join(self.sink.lines)
        for reason in self.reasons:
            assert output.count(reason) == 1, "one notice per reason"


TestProgressMachine = ProgressMachine.TestCase
TestProgressMachine.settings = settings(max_examples=40, stateful_step_count=20)
