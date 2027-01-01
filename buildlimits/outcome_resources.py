"""Own the recorder's helper reaper and asynchronous store writer.

The recorder runs on the supervisor's selector thread. D17 allows a bounded
join only while the supervisor shuts down, so the two paths are kept apart by
name: ``service_failed`` never waits, and only ``close`` spends a deadline.
Each step is protected on its own, because one failing cleanup must not skip
the other or escape into admission decisions.
"""

import contextlib
import time
import typing as typ

from buildlimits.supervisor_outcome_setup import OUTCOME_CLOSE_SECONDS

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.nonblocking_child import ChildReaper
    from buildlimits.outcome_ports import OutcomeStorePort

_REAP_INTERVAL_SECONDS = 0.01


class OutcomeResources:
    """Reap the statistics helper and close the store within a bound."""

    def __init__(
        self,
        reaper: ChildReaper,
        writer: OutcomeStorePort,
        clock: cabc.Callable[[], float],
    ) -> None:
        """Bind the two owned resources and the supervisor's monotonic clock."""
        self._reaper = reaper
        self._writer = writer
        self._clock = clock

    @property
    def reaper(self) -> ChildReaper:
        """The reaper shared with the statistics query port.

        Returns
        -------
        ChildReaper
            The one reaper that owns the query helper processes.
        """
        return self._reaper

    @property
    def writer(self) -> OutcomeStorePort:
        """The asynchronous writer the recorder enqueues records to.

        Returns
        -------
        OutcomeStorePort
            The writer whose salt, results and ``append`` never wait.
        """
        return self._writer

    def service_failed(self) -> None:
        """Advance cancelled cleanup without waiting for it to finish.

        Examples
        --------
        A stalled writer accepts ``close(0.0)`` and returns immediately.
        """
        with contextlib.suppress(Exception):
            self._reaper.poll(self._clock())
        with contextlib.suppress(Exception):
            self._writer.close(0.0)

    def close(self, timeout: float, take: cabc.Callable[[object], None]) -> bool:
        """Reap the helper, close the store, then hand over what it finished.

        Parameters
        ----------
        timeout : float
            The shutdown bound, capped at ``OUTCOME_CLOSE_SECONDS``.
        take : Callable[[object], None]
            Takes each writer result; one that raises is skipped.

        Returns
        -------
        bool
            ``False`` when the writer did not confirm that it stopped: it was
            still working at the bound, or its close raised. What it holds
            may then never be reported.

        Examples
        --------
        ``close(1.0, take)`` returns within one second of a stuck writer.
        """
        wait = min(max(timeout, 0.0), OUTCOME_CLOSE_SECONDS)
        deadline = time.monotonic() + wait
        with contextlib.suppress(Exception):
            self._reap_until(deadline)
        is_stopped = False
        with contextlib.suppress(Exception):
            remaining = max(0.0, deadline - time.monotonic())
            is_stopped = self._writer.close(remaining)
        with contextlib.suppress(Exception):
            for result in self._writer.results():
                with contextlib.suppress(Exception):
                    take(result)
        return is_stopped

    def _reap_until(self, deadline: float) -> None:
        """Poll the reaper until it is empty or the shutdown deadline passes."""
        while True:
            self._reaper.poll(self._clock())
            if not self._reaper.active_count or time.monotonic() >= deadline:
                return
            time.sleep(
                min(_REAP_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic()))
            )


__all__ = ["OutcomeResources"]
