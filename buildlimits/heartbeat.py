"""The adapters' heartbeat: progress lines on standard error.

Cargo shows nothing while a compiler runs, so a queued or long compilation
looks hung. The adapter writes a line at a fixed interval, saying first what
the build is waiting for and then how long it has been compiling, as the RFC
requires. Compiling lines keep the ``[rustc-heartbeat]`` prefix of
``notdeadyet``, the managed compiler wrapper the adapter replaces, and the
interval honours its ``RUSTC_HEARTBEAT_SECS`` unless
``BUILD_LIMITS_HEARTBEAT_SECS`` overrides it.
"""

import collections
import contextlib
import io
import math
import os
import sys
import time
import typing as typ
from pathlib import Path
from threading import Lock, Thread, current_thread

from buildlimits.adapter_progress import ProgressEvent, render

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.adapter_progress import Stage

DEFAULT_HEARTBEAT_SECONDS = 45.0
MAX_PENDING_NOTICES = 3


def crate_label(argv: cabc.Sequence[str]) -> str:
    """Name the crate being compiled, for heartbeat lines.

    Parameters
    ----------
    argv : Sequence[str]
        The compiler argument vector.

    Returns
    -------
    str
        The ``--crate-name`` value, or the compiler's file name.

    Examples
    --------
    >>> crate_label(["rustc", "--crate-name", "serde", "src/lib.rs"])
    'serde'
    >>> crate_label(["/x/rustc", "-vV"])
    'rustc'
    """
    for index, argument in enumerate(argv[:-1]):
        if argument == "--crate-name":
            return argv[index + 1]
    return Path(argv[0]).name


def positive_seconds(
    env: cabc.Mapping[str, str], names: cabc.Iterable[str], default: float
) -> float:
    """Read the first finite, positive duration among several variables.

    An adapter runs inside someone else's build, so a malformed setting must
    not end it with a traceback: an unparsable, non-finite or non-positive
    value is skipped, exactly as if the variable were unset.

    Parameters
    ----------
    env : Mapping[str, str]
        The environment.
    names : Iterable[str]
        The variables to try, in order of precedence.
    default : float
        The duration used when no variable holds a valid value.

    Returns
    -------
    float
        The first valid value, or ``default``.

    Examples
    --------
    >>> positive_seconds({"A": "inf", "B": "2.5"}, ("A", "B"), 9.0)
    2.5
    >>> positive_seconds({"A": "5m"}, ("A",), 9.0)
    9.0
    """
    for name in names:
        with contextlib.suppress(KeyError, ValueError):
            value = float(env[name])
            if math.isfinite(value) and value > 0:
                return value
    return default


def heartbeat_seconds(env: cabc.Mapping[str, str]) -> float:
    """Read the heartbeat interval.

    Parameters
    ----------
    env : Mapping[str, str]
        The environment.

    Returns
    -------
    float
        ``BUILD_LIMITS_HEARTBEAT_SECS``, then ``RUSTC_HEARTBEAT_SECS``, then
        the default; invalid, non-finite or non-positive values fall back to
        the next candidate. Clamp to 0.1 seconds through one day.
    """
    return min(
        86400.0,
        max(
            0.1,
            positive_seconds(
                env,
                ("BUILD_LIMITS_HEARTBEAT_SECS", "RUSTC_HEARTBEAT_SECS"),
                DEFAULT_HEARTBEAT_SECONDS,
            ),
        ),
    )


class Heartbeat:
    """Track invocation progress on a monotonic clock.

    Parameters
    ----------
    label : str
        The crate being compiled.
    interval : float
        Seconds between lines.
    clock : Callable[[], float]
        A monotonic clock.
    writer : ProgressWriter | None
        Invocation sink used by the adapter. Timing-only callers default to silence.
    """

    def __init__(
        self,
        label: str,
        interval: float,
        clock: cabc.Callable[[], float] = time.monotonic,
        *,
        writer: ProgressWriter | None = None,
    ) -> None:
        """Start the waiting phase at the current time."""
        self.label = label
        self.interval = interval
        self.clock = clock
        self.phase_started = clock()
        self.next_due = self.phase_started + interval
        self.running = False
        self.writer = writer if writer is not None else ProgressWriter(None)
        self.ahead: int | None = None

    def observe(self, stage: Stage, detail: str | None = None) -> str | None:
        """Render a transition without performing I/O.

        Returns
        -------
        str | None
            The notice, or silence for ordinary transitions such as queued.
        """
        elapsed = int(self.clock() - self.phase_started)
        return render(ProgressEvent(stage, self.label, elapsed, self.ahead, detail))

    def admitted(self) -> None:
        """Switch from waiting lines to compiling lines."""
        self.ahead = None
        self.running = True
        self.phase_started = self.clock()
        self.next_due = self.phase_started + self.interval

    def timeout(self) -> float:
        """Return the seconds until the next line is due.

        Returns
        -------
        float
            A non-negative wait.
        """
        return max(0.0, self.next_due - self.clock())

    def tick(self, waiting_for: str = "a compile slot") -> str | None:
        """Produce a line if one is due.

        Parameters
        ----------
        waiting_for : str
            What a waiting line says the build is waiting for.

        Returns
        -------
        str | None
            The line to write, or ``None``.
        """
        now = self.clock()
        if now < self.next_due:
            return None
        self.next_due = now + self.interval
        elapsed = int(now - self.phase_started)
        if self.running:
            return render(ProgressEvent("active", self.label, elapsed))
        ahead = self.ahead if waiting_for == "a compile slot" else None
        return render(ProgressEvent("waiting", self.label, elapsed, ahead, waiting_for))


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
            self._thread = thread
            try:
                thread.start()
            except RuntimeError:
                self._thread = None
                return False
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
        """Offer a line without waiting for stderr, e.g. writer.report(beat.tick()).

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


def report_transition(beat: Heartbeat, stage: Stage, detail: str | None = None) -> None:
    """Observe every transition and offer its notice to the invocation writer."""
    beat.writer.report(beat.observe(stage, detail), stage=stage, notice=True)
