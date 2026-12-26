"""The adapters' heartbeat: progress lines on standard error.

Cargo shows nothing while a compiler runs, so a queued or long compilation
looks hung. The adapter writes a line at a fixed interval, saying first what
the build is waiting for and then how long it has been compiling, as the RFC
requires. Compiling lines keep the ``[rustc-heartbeat]`` prefix of
``notdeadyet``, the managed compiler wrapper the adapter replaces, and the
interval honours its ``RUSTC_HEARTBEAT_SECS`` unless
``BUILD_LIMITS_HEARTBEAT_SECS`` overrides it.
"""

import contextlib
import io
import math
import os
import sys
import time
import typing as typ
from pathlib import Path
from threading import Thread

from buildlimits.adapter_progress import ProgressEvent, render

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.adapter_progress import Stage

DEFAULT_HEARTBEAT_SECONDS = 45.0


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
    """Writes progress lines to standard error at a fixed interval.

    Parameters
    ----------
    label : str
        The crate being compiled.
    interval : float
        Seconds between lines.
    clock : Callable[[], float]
        A monotonic clock.
    """

    def __init__(
        self,
        label: str,
        interval: float,
        clock: cabc.Callable[[], float] = time.monotonic,
    ) -> None:
        """Start the waiting phase at the current time."""
        self.label = label
        self.interval = interval
        self.clock = clock
        self.phase_started = clock()
        self.next_due = self.phase_started + interval
        self.running = False
        self._announced: set[Stage] = set()
        self.ahead: int | None = None

    def observe(self, stage: Stage, detail: str | None = None) -> None:
        """Report a transition, for example observe("queued") after a position."""
        elapsed = int(self.clock() - self.phase_started)
        event = ProgressEvent(stage, self.label, elapsed, self.ahead, detail)
        line = render(event)
        if stage in {"busy", "restarting"}:
            if stage in self._announced:
                return
            self._announced.add(stage)
        report(line)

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
class _Writer:
    """Retain the one outstanding write for the adapter's single event loop."""

    thread: Thread | None = None

    def offer(self, stream: typ.TextIO, payload: bytes) -> None:
        """Drop a pulse while the previous write still occupies its worker."""
        if self.thread is not None and self.thread.is_alive():
            return
        self.thread = Thread(target=_deliver, args=(stream, payload), daemon=True)
        self.thread.start()


_WRITER = _Writer()


def _deliver(stream: typ.TextIO, payload: bytes) -> None:
    """Borrow stderr for one write without extending descriptor ownership."""
    with contextlib.suppress(OSError, ValueError, RuntimeError, AttributeError):
        os.write(stream.fileno(), payload)


def report(line: str | None) -> None:
    """Offer one progress line without waiting for stderr, e.g. report(beat.tick())."""
    if line is None or sys.stderr is None:
        return
    if isinstance(sys.stderr, io.TextIOWrapper) and isinstance(
        sys.stderr.buffer, io.BytesIO
    ):
        write_line(line)
        return
    with contextlib.suppress(OSError, ValueError, RuntimeError, AttributeError):
        _WRITER.offer(sys.stderr, (line + "\n").encode("utf-8", "replace"))


def diagnostic(line: str | None) -> None:
    """Give a final diagnostic a bounded delivery opportunity before exit."""
    if line is None or sys.stderr is None:
        return
    budget = 0.05
    started = time.monotonic()
    previous = _WRITER.thread
    if previous is not None and previous.is_alive():
        previous.join(timeout=budget)
    report(line)
    worker = _WRITER.thread
    if worker is None or worker is previous:
        return
    if worker.is_alive():
        remaining = budget - (time.monotonic() - started)
        worker.join(timeout=max(0.0, remaining))


def write_line(line: str | None) -> None:
    """Write one admission progress line, if supplied.

    Parameters
    ----------
    line : str | None
        Progress text; None means no heartbeat is due.
    """
    if line is not None:
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
