"""Deliver adapter pulses and notices to a borrowed stderr stream.

The adapter shares one ProgressWriter across scheduling and terminal errors.
A blocked write drops subsequent pulses. Pending notices have a fixed bound
and can be lost when the process exits, so they never hold admission open.
"""

import collections
import contextlib
import enum
import os
import time
import typing as typ
from threading import Lock, Thread, current_thread

from buildlimits.progress_loss import LossCause, LossLedger

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.progress_loss import LossRecorder, LossSummary

MAX_PENDING_NOTICES = 3

type RenderJob = cabc.Callable[[], str | None]
type Payload = bytes | RenderJob


def _render_payload(job: RenderJob, losses: LossRecorder) -> bytes | None:
    """Contain formatter failures on the output worker.

    Returns
    -------
    bytes | None
        Encoded output, or no payload when formatting fails or stays silent.
    """
    with contextlib.suppress(Exception):
        line = job()
        if line is not None:
            return (line + "\n").encode("utf-8", "replace")
        return None
    losses.record(LossCause.RENDER_EXCEPTION)
    return None


class Delivery(enum.Enum):
    """The immediate result of offering a line, independent of a later write."""

    ACCEPTED = enum.auto()
    DROPPED = enum.auto()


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
    """Own delivery scheduling and bounded transport for one stderr stream.

    Admission scheduling and event formatting belong to the presenter. This
    adapter keeps its worker, pending queue and borrowed descriptor together:
    splitting them would expose the atomic busy/queue decision across owners.
    Callback formatting runs here only to isolate arbitrary caller latency.
    For example, render(callback) accepts work without awaiting its result.
    """

    def __init__(
        self,
        stream: typ.TextIO | None,
        *,
        losses: LossRecorder | None = None,
        write: cabc.Callable[[int, bytes], int] = os.write,
        thread_starter: cabc.Callable[[Thread], None] = Thread.start,
    ) -> None:
        """Borrow one invocation stream and start with no outstanding write."""
        self.stream = stream
        self._write = write
        self._thread_starter = thread_starter
        self._thread: Thread | None = None
        self._pending: collections.deque[tuple[typ.TextIO | None, Payload]] = (
            collections.deque()
        )
        self._lock = Lock()
        self._losses: LossRecorder = losses if losses is not None else LossLedger()

    @property
    def dropped(self) -> int:
        """Known losses, readable without locking during signal finalization."""
        return self._losses.summary.dropped

    @property
    def losses(self) -> dict[LossCause, int]:
        """Expose fixed loss categories without retaining exception messages."""
        return self._losses.snapshot()

    @property
    def loss_summary(self) -> LossSummary:
        """Expose loss totals atomically without taking the writer lock."""
        return self._losses.summary

    def _offer(
        self, stream: typ.TextIO | None, payload: Payload, *, notice: bool = False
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

    def _drain(self, stream: typ.TextIO | None, payload: Payload) -> None:
        """Write queued notices after the current line, then release the slot."""
        worker = current_thread()
        while True:
            output = payload if isinstance(payload, bytes) else None
            if not isinstance(payload, bytes):
                output = _render_payload(payload, self._losses)
            if output is not None:
                self._write_payload(stream, output)
            with self._lock:
                if self._pending:
                    stream, payload = self._pending.popleft()
                    continue
                if self._thread is worker:
                    self._thread = None
                return

    def _write_payload(self, stream: typ.TextIO | None, payload: bytes) -> None:
        """Record output failures without terminating the queue worker."""
        if stream is None:
            self._losses.record(LossCause.NO_STREAM)
            return
        try:
            written = self._write(stream.fileno(), payload)
        except OSError, ValueError, RuntimeError, AttributeError:
            self._losses.record(LossCause.WRITE_EXCEPTION)
        else:
            if written != len(payload):
                self._losses.record(LossCause.SHORT_WRITE)

    def render(self, job: RenderJob, *, notice: bool = False) -> Delivery:
        """Offer a formatter on the existing bounded output worker.

        Returns
        -------
        Delivery
            Whether the job was accepted, independently of its eventual output.
        """
        try:
            accepted = self._offer(self.stream, job, notice=notice)
        except OSError, ValueError, RuntimeError, AttributeError:
            self._losses.record(LossCause.OFFER_FAILURE)
            return Delivery.DROPPED
        return Delivery.ACCEPTED if accepted else Delivery.DROPPED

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
