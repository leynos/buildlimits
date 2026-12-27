"""The adapters' heartbeat: progress lines on standard error.

Cargo shows nothing while a compiler runs, so a queued or long compilation
looks hung. The adapter writes a line at a fixed interval, saying first what
the build is waiting for and then how long it has been compiling, as the RFC
requires. Compiling lines keep the ``[rustc-heartbeat]`` prefix of
``notdeadyet``, the managed compiler wrapper the adapter replaces, and the
interval honours its ``RUSTC_HEARTBEAT_SECS`` unless
``BUILD_LIMITS_HEARTBEAT_SECS`` overrides it.

The adapter consumes due lines through ProgressWriter. While a write is
blocked the writer drops pulses. Pending notices may be lost at shutdown.
"""

import time
import typing as typ

from buildlimits.adapter_progress import ProgressEvent, render
from buildlimits.heartbeat_config import (
    DEFAULT_HEARTBEAT_SECONDS as DEFAULT_HEARTBEAT_SECONDS,
)
from buildlimits.heartbeat_config import crate_label as crate_label
from buildlimits.heartbeat_config import heartbeat_seconds as heartbeat_seconds
from buildlimits.heartbeat_config import positive_seconds as positive_seconds
from buildlimits.heartbeat_writer import ProgressWriter as ProgressWriter
from buildlimits.heartbeat_writer import diagnostic as diagnostic

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.adapter_progress import Stage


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

    def take_due_line(self, waiting_for: str = "a compile slot") -> str | None:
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


def report_transition(beat: Heartbeat, stage: Stage, detail: str | None = None) -> None:
    """Observe every transition and offer its notice to the invocation writer."""
    if stage in {"busy", "restarting"}:
        beat.ahead = None
    beat.writer.report(beat.observe(stage, detail), stage=stage, notice=True)


def paced_sleep(
    beat: Heartbeat, sleep: cabc.Callable[[float], None], delay: float
) -> None:
    """Split an admission backoff at pulse deadlines without making requests."""
    end = beat.clock() + delay
    while delay > 0:
        beat.writer.report(beat.take_due_line())
        chunk = min(delay, beat.timeout())
        if chunk > 0:
            sleep(chunk)
        delay = min(delay - chunk, end - beat.clock())
    beat.writer.report(beat.take_due_line())
