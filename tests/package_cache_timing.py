"""The clock the package-cache scenarios read and the exits they time with it."""

import dataclasses as dc
import threading
import time
import typing as typ

from harness_processes import wait_for

if typ.TYPE_CHECKING:
    import collections.abc as cabc

type Clock = cabc.Callable[[], float]
"""A monotonic clock, in seconds, that the caller supplies."""


@dc.dataclass(frozen=True, slots=True)
class Timing:
    """The one clock a scenario polls and measures with.

    A test supplies a pair it controls, so a deadline passes without a wait.
    """

    clock: Clock
    sleep: cabc.Callable[[float], None]
    """Sleeps for a number of seconds between polls."""

    def wait_until(self, condition: cabc.Callable[[], bool], timeout: float) -> bool:
        """Poll ``condition`` until it holds or ``timeout`` seconds pass.

        Parameters
        ----------
        condition : Callable[[], bool]
            The condition to poll.
        timeout : float
            The longest to wait, in this timing's seconds.

        Returns
        -------
        bool
            Whether the condition held before the deadline.
        """
        return wait_for(condition, timeout, clock=self.clock, sleep=self.sleep)


HOST_TIMING = Timing(time.monotonic, time.sleep)
"""The host's own clock, for scenarios that run real processes."""


class _Waitable(typ.Protocol):
    """Anything with a blocking ``wait``, as a ``Popen`` has."""

    def wait(self) -> int:
        """Block until the process exits and return its status."""
        ...


class ExitClock:
    """Record when a process exits, whatever else is slow to look.

    ``ObservedProcess.finish`` reads the clock after the process exits, after
    its stderr reader joins and, in a sequence of ``finish`` calls, after the
    earlier ones return. A waiter's duration taken there carries all of that
    delay. A thread parked in ``wait`` stamps the exit as it happens.
    """

    def __init__(self, process: _Waitable, clock: Clock) -> None:
        """Hold ``process`` and the ``clock`` that stamps its exit.

        Construction starts nothing; call :meth:`start`.
        """
        self._process = process
        self._clock = clock
        self._ended = 0.0
        self._exited = threading.Event()

    def start(self) -> typ.Self:
        """Park a thread in ``wait`` so the exit is stamped as it happens.

        Returns
        -------
        ExitClock
            This clock, already watching the process.
        """
        threading.Thread(target=self._wait, daemon=True).start()
        return self

    def _wait(self) -> None:
        """Stamp the clock's time at which the process exits."""
        self._process.wait()
        self._ended = self._clock()
        self._exited.set()

    def ended_at(self, timeout: float) -> float:
        """Return the monotonic time the process exited.

        Parameters
        ----------
        timeout : float
            Longest to wait for the exit, in seconds.

        Returns
        -------
        float
            The clock's time stamped when the process exited.

        Raises
        ------
        RuntimeError
            If the process has not exited within ``timeout``.
        """
        if not self._exited.wait(timeout):
            msg = "the process had not exited when its exit time was read"
            raise RuntimeError(msg)
        return self._ended
