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

from buildlimits.metrics_schema import MAX_COUNTER

if typ.TYPE_CHECKING:
    import collections.abc as cabc

MAX_PENDING_NOTICES = 3


class Delivery(enum.Enum):
    """The immediate result of offering a line, independent of a later write."""

    ACCEPTED = enum.auto()
    DROPPED = enum.auto()


# Never queue behind a stopped reader. A daemon can block in the kernel
# without retaining the interpreter's buffered stderr lock during shutdown.
class ProgressWriter:
    """Write pulses singly and retain a bounded set of one-time notices."""

    def __init__(
        self,
        stream: typ.TextIO | None,
        *,
        write: cabc.Callable[[int, bytes], int] = os.write,
    ) -> None:
        """Borrow one invocation stream and start with no outstanding write."""
        self.stream = stream
        self._write = write
        self._thread: Thread | None = None
        self._pending: collections.deque[tuple[typ.TextIO, bytes]] = collections.deque()
        self._lock = Lock()
        self._dropped = 0

    @property
    def dropped(self) -> int:
        """Known losses, readable without locking during signal finalization."""
        return self._dropped

    def _record_loss(self) -> None:
        """Serialize concurrent submission and write failures."""
        with self._lock:
            self._dropped = min(MAX_COUNTER, self._dropped + 1)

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
                if not notice or len(self._pending) >= MAX_PENDING_NOTICES:
                    return False
                self._pending.append((stream, payload))
                return True
            thread = Thread(target=self._drain, args=(stream, payload), daemon=True)
            # The worker must take this lock to retire. Publish it only after
            # startup succeeds, so a failed start leaves nothing to join.
            thread.start()
            self._thread = thread
            return True

    def _drain(self, stream: typ.TextIO, payload: bytes) -> None:
        """Write queued notices after the current line, then release the slot."""
        worker = current_thread()
        while True:
            try:
                written = self._write(stream.fileno(), payload)
            except OSError, ValueError, RuntimeError, AttributeError:
                written = 0
            if written != len(payload):
                self._record_loss()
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
        if self.stream is not None:
            payload = (line + "\n").encode("utf-8", "replace")
            with contextlib.suppress(OSError, ValueError, RuntimeError, AttributeError):
                if self._offer(self.stream, payload, notice=notice):
                    return Delivery.ACCEPTED
        self._record_loss()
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

    def diagnostic(
        self, line: str | None, *, clock: cabc.Callable[[], float] = time.monotonic
    ) -> Delivery:
        """Share a 50 ms budget between pending traffic and a terminal error.

        Returns
        -------
        Delivery
            Submission status. A timeout after acceptance cannot prove delivery.
        """
        if line is None or self.stream is None:
            return Delivery.DROPPED
        budget = 0.05
        started = clock()
        if not self.wait(budget):
            return Delivery.DROPPED
        result = self.report(line)
        if result is Delivery.ACCEPTED:
            self.wait(max(0.0, budget - (clock() - started)))
        return result
