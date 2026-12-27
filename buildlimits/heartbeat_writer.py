"""Deliver adapter pulses and notices to a borrowed stderr stream.

The adapter shares one ProgressWriter across scheduling and terminal errors.
A blocked write drops subsequent pulses. Pending notices have a fixed bound
and can be lost when the process exits, so they never hold admission open.
"""

import collections
import contextlib
import io
import os
import sys
import time
import typing as typ
from threading import Lock, Thread, current_thread

if typ.TYPE_CHECKING:
    from buildlimits.adapter_progress import Stage

MAX_PENDING_NOTICES = 3


# Never queue behind a stopped reader. A daemon can block in the kernel
# without retaining the interpreter's buffered stderr lock during shutdown.
class ProgressWriter:
    """Write pulses singly and retain a bounded set of one-time notices."""

    def __init__(self, stream: typ.TextIO | None) -> None:
        """Borrow one invocation stream and start with no outstanding write."""
        self.stream = stream
        self._announced: set[Stage] = set()
        self._thread: Thread | None = None
        self._pending: collections.deque[tuple[typ.TextIO, bytes]] = collections.deque()
        self._lock = Lock()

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
            _deliver(stream, payload)
            with self._lock:
                if self._pending:
                    stream, payload = self._pending.popleft()
                    continue
                if self._thread is worker:
                    self._thread = None
                return

    def report(
        self, line: str | None, *, notice: bool = False, stage: Stage | None = None
    ) -> bool:
        """Offer a line without waiting for stderr.

        Returns
        -------
        bool
            Whether the stream or bounded queue accepted the line.
        """
        if stage in self._announced:
            return False
        accepted = self._send(line, notice=notice)
        if accepted and stage in {"busy", "restarting"}:
            self._announced.add(stage)
        return accepted

    def _send(self, line: str | None, *, notice: bool) -> bool:
        """Isolate failures of the borrowed stream from the compiler.

        Returns
        -------
        bool
            Whether this line reached the stream or queue.
        """
        stream = self.stream
        if line is None or stream is None:
            return False
        with contextlib.suppress(OSError, ValueError, RuntimeError, AttributeError):
            if isinstance(stream, io.TextIOWrapper) and isinstance(
                stream.buffer, io.BytesIO
            ):
                stream.write(line + "\n")
                stream.flush()
                return True
            return self._offer(
                stream, (line + "\n").encode("utf-8", "replace"), notice=notice
            )
        return False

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

    def diagnostic(self, line: str | None) -> None:
        """Share a 50 ms budget between pending traffic and a terminal error."""
        if line is None or self.stream is None:
            return
        budget = 0.05
        started = time.monotonic()
        if self.wait(budget) and self.report(line):
            self.wait(max(0.0, budget - (time.monotonic() - started)))


def diagnostic(line: str | None) -> None:
    """Deliver a standalone diagnostic before an invocation has begun."""
    ProgressWriter(sys.stderr).diagnostic(line)


def _deliver(stream: typ.TextIO, payload: bytes) -> None:
    """Borrow stderr for one write without extending descriptor ownership."""
    with contextlib.suppress(OSError, ValueError, RuntimeError, AttributeError):
        os.write(stream.fileno(), payload)
