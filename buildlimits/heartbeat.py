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

from buildlimits.adapter_progress import ProgressEvent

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
        self.ahead: int | None = None

    def set_queue_position(self, position: int) -> None:
        """Store the position from the latest queued supervisor reply.

        Examples
        --------
        >>> heartbeat = Heartbeat("demo", 1.0)
        >>> heartbeat.set_queue_position(2)
        >>> heartbeat.ahead
        2
        """
        self.ahead = position

    def clear_queue_position(self) -> None:
        """Forget the invocation's previous queue membership.

        Examples
        --------
        >>> heartbeat = Heartbeat("demo", 1.0)
        >>> heartbeat.set_queue_position(2)
        >>> heartbeat.clear_queue_position()
        >>> heartbeat.ahead is None
        True
        """
        self.ahead = None

    def record_queue_event(
        self, update: int | typ.Literal["busy", "restarting"]
    ) -> ProgressEvent:
        """Apply an observed queue position or an explicit refusal.

        Returns
        -------
        ProgressEvent
            The new position or a refusal without stale queue membership.
        """
        self.ahead = update if isinstance(update, int) else None
        return self.observe("queued" if isinstance(update, int) else update)

    def observe(self, stage: Stage, detail: str | None = None) -> ProgressEvent:
        """Build a transition event without changing queue position.

        Returns
        -------
        ProgressEvent
            The observed phase, elapsed time and supplied queue position.
        """
        elapsed = int(self.clock() - self.phase_started)
        ahead = None if stage in {"busy", "restarting"} else self.ahead
        return ProgressEvent(stage, self.label, elapsed, ahead, detail)

    def admitted(self) -> None:
        """Switch from waiting lines to compiling lines."""
        self.clear_queue_position()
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

    def take_due_event(
        self, waiting_for: str | None = None, *, show_position: bool | None = None
    ) -> ProgressEvent | None:
        """Consume one due deadline and return a pulse observation.

        Parameters
        ----------
        waiting_for : str | None
            An alternative wait reason. Omit for a compile slot.
        show_position : bool | None
            Include queue position for an alternative wait reason.

        Returns
        -------
        ProgressEvent | None
            The pulse to render, or ``None``.
        """
        now = self.clock()
        if now < self.next_due:
            return None
        self.next_due = now + self.interval
        elapsed = int(now - self.phase_started)
        if self.running:
            return ProgressEvent("active", self.label, elapsed)
        if show_position is None:
            show_position = waiting_for is None
        if waiting_for is None:
            waiting_for = "a compile slot"
        ahead = self.ahead if show_position else None
        return ProgressEvent("waiting", self.label, elapsed, ahead, waiting_for)
