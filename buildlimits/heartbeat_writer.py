"""Deliver adapter pulses and notices to a borrowed stderr stream.

The adapter shares one ProgressWriter across scheduling and terminal errors.
A blocked write drops subsequent pulses. Pending notices have a fixed bound
and can be lost when the process exits, so they never hold admission open.
"""

import collections
import dataclasses
import enum
import os
import time
import typing as typ
from threading import Lock, Thread, current_thread

from buildlimits.metrics_schema import MAX_COUNTER

if typ.TYPE_CHECKING:
    import collections.abc as cabc

MAX_PENDING_NOTICES = 3


class Delivery(enum.Enum):
    """The immediate result of offering a line, independent of a later write."""

    ACCEPTED = enum.auto()
    DROPPED = enum.auto()


class LossCause(enum.Enum):
    """Bounded reasons why a progress line was not delivered."""

    NO_STREAM = enum.auto()
    PULSE_BUSY = enum.auto()
    NOTICE_QUEUE_FULL = enum.auto()
    OFFER_FAILURE = enum.auto()
    THREAD_START_FAILURE = enum.auto()
    WRITE_EXCEPTION = enum.auto()
    SHORT_WRITE = enum.auto()
    DIAGNOSTIC_BUDGET = enum.auto()


@dataclasses.dataclass(frozen=True, slots=True)
class LossSummary:
    """One immutable, lock-free view of observed progress loss."""

    dropped: int
    dominant_cause: LossCause | None


class LossLedger:
    """Count delivery failures without retaining unbounded error details."""

    def __init__(self) -> None:
        """Start with no observed delivery failures."""
        self._lock = Lock()
        self._dropped = 0
        self._counts = dict.fromkeys(LossCause, 0)
        self._summary = LossSummary(0, None)

    @property
    def dropped(self) -> int:
        """The total, read without locking during signal finalization."""
        return self._dropped

    @property
    def summary(self) -> LossSummary:
        """The latest immutable view, available without waiting for the writer."""
        return self._summary

    def record(self, cause: LossCause) -> None:
        """Record one fixed category without retaining exception details."""
        with self._lock:
            self._dropped = min(MAX_COUNTER, self._dropped + 1)
            self._counts[cause] = min(MAX_COUNTER, self._counts[cause] + 1)
            dominant = max(LossCause, key=self._counts.__getitem__)
            self._summary = LossSummary(
                self._dropped, dominant if self._counts[dominant] else None
            )

    def snapshot(self) -> dict[LossCause, int]:
        """Copy cause counts while keeping the signal-path total lock-free.

        Returns
        -------
        dict[LossCause, int]
            An independent copy of the fixed cause counters.
        """
        with self._lock:
            return self._counts.copy()


class DiagnosticWriter(typ.Protocol):
    """The bounded writer operations used by terminal diagnostics."""

    stream: typ.TextIO | None

    def record_budget_loss(self) -> None:
        """Count a terminal line rejected before submission."""

    def report(self, line: str | None, *, notice: bool = False) -> Delivery:
        """Offer one diagnostic line."""

    def wait(self, timeout: float) -> bool:
        """Wait for the current asynchronous write for a bounded time."""


class TerminalDiagnostic:
    """Apply one 50 ms budget to a terminal line and outstanding output."""

    BUDGET_SECONDS = 0.05

    def __init__(self, clock: cabc.Callable[[], float]) -> None:
        """Use an injected monotonic clock for the shared output budget."""
        self._clock = clock

    def submit(self, writer: DiagnosticWriter, line: str | None) -> Delivery:
        """Wait for prior output, then offer a terminal diagnostic.

        Returns
        -------
        Delivery
            Whether the writer accepted the line within the shared budget.
        """
        if line is None or writer.stream is None:
            return Delivery.DROPPED
        started = self._clock()
        if not writer.wait(self.BUDGET_SECONDS):
            writer.record_budget_loss()
            return Delivery.DROPPED
        result = writer.report(line)
        if result is Delivery.ACCEPTED:
            elapsed = self._clock() - started
            writer.wait(max(0.0, self.BUDGET_SECONDS - elapsed))
        return result


# Never queue behind a stopped reader. A daemon can block in the kernel
# without retaining the interpreter's buffered stderr lock during shutdown.
class ProgressWriter:
    """Write pulses singly and retain a bounded set of one-time notices."""

    def __init__(
        self,
        stream: typ.TextIO | None,
        *,
        write: cabc.Callable[[int, bytes], int] = os.write,
        thread_starter: cabc.Callable[[Thread], None] = Thread.start,
    ) -> None:
        """Borrow one invocation stream and start with no outstanding write."""
        self.stream = stream
        self._write = write
        self._thread_starter = thread_starter
        self._thread: Thread | None = None
        self._pending: collections.deque[tuple[typ.TextIO, bytes]] = collections.deque()
        self._lock = Lock()
        self._losses = LossLedger()

    @property
    def dropped(self) -> int:
        """Known losses, readable without locking during signal finalization."""
        return self._losses.dropped

    @property
    def losses(self) -> dict[LossCause, int]:
        """Expose fixed loss categories without retaining exception messages."""
        return self._losses.snapshot()

    @property
    def loss_summary(self) -> LossSummary:
        """Expose loss totals atomically without taking the writer lock."""
        return self._losses.summary

    def _offer(
        self, stream: typ.TextIO, payload: bytes, *, notice: bool = False
    ) -> bool:
        """Keep a notice behind one blocked pulse, while dropping extra pulses.

        Returns
        -------
        bool
            Whether the active writer or bounded notice queue accepted the line.
        """
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                if not notice:
                    self._losses.record(LossCause.PULSE_BUSY)
                    return False
                if len(self._pending) >= MAX_PENDING_NOTICES:
                    self._losses.record(LossCause.NOTICE_QUEUE_FULL)
                    return False
                self._pending.append((stream, payload))
                return True
            thread = Thread(target=self._drain, args=(stream, payload), daemon=True)
            # The worker must take this lock to retire. Publish it only after
            # startup succeeds, so a failed start leaves nothing to join.
            try:
                self._thread_starter(thread)
            except OSError, ValueError, RuntimeError, AttributeError:
                self._losses.record(LossCause.THREAD_START_FAILURE)
                return False
            self._thread = thread
            return True

    def _drain(self, stream: typ.TextIO, payload: bytes) -> None:
        """Write queued notices after the current line, then release the slot."""
        worker = current_thread()
        while True:
            try:
                written = self._write(stream.fileno(), payload)
            except OSError, ValueError, RuntimeError, AttributeError:
                self._losses.record(LossCause.WRITE_EXCEPTION)
            else:
                if written != len(payload):
                    self._losses.record(LossCause.SHORT_WRITE)
            with self._lock:
                if self._pending:
                    stream, payload = self._pending.popleft()
                    continue
                if self._thread is worker:
                    self._thread = None
                return

    def report(self, line: str | None, *, notice: bool = False) -> Delivery:
        """Offer a line without waiting for stderr.

        Stream access, worker startup and writes tolerate OSError, ValueError,
        RuntimeError and AttributeError. A later write failure cannot change the
        result returned when the worker or queue accepted the line.

        Returns
        -------
        Delivery
            ACCEPTED for a submitted line, DROPPED for rejection or no output.
        """
        if line is None:
            return Delivery.DROPPED
        if self.stream is None:
            self._losses.record(LossCause.NO_STREAM)
            return Delivery.DROPPED
        payload = (line + "\n").encode("utf-8", "replace")
        try:
            accepted = self._offer(self.stream, payload, notice=notice)
        except OSError, ValueError, RuntimeError, AttributeError:
            self._losses.record(LossCause.OFFER_FAILURE)
            return Delivery.DROPPED
        if accepted:
            return Delivery.ACCEPTED
        return Delivery.DROPPED

    def wait(self, timeout: float) -> bool:
        """Bound the wait for any active write.

        Returns
        -------
        bool
            Whether the stream is ready for another write.
        """
        worker = self._thread
        if worker is None:
            return True
        worker.join(timeout=timeout)
        return not worker.is_alive()

    def record_budget_loss(self) -> None:
        """Count only a diagnostic that could not be offered in time."""
        self._losses.record(LossCause.DIAGNOSTIC_BUDGET)

    def diagnostic(
        self, line: str | None, *, clock: cabc.Callable[[], float] = time.monotonic
    ) -> Delivery:
        """Share a 50 ms budget between pending traffic and a terminal error.

        Returns
        -------
        Delivery
            Submission status. A timeout after acceptance cannot prove delivery.
        """
        return TerminalDiagnostic(clock).submit(self, line)
