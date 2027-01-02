"""Own the recorder's helper reaper and asynchronous store writer.

The recorder runs on the supervisor's selector thread. D17 allows a bounded
join only while the supervisor shuts down, so the two paths are kept apart by
name: ``service_failed`` never waits, and only ``close`` spends a deadline.
Each step is protected on its own, because one failing cleanup must not skip
the other or escape into admission decisions.
"""

import contextlib
import dataclasses as dc
import typing as typ

from buildlimits.supervisor_outcome_setup import OUTCOME_CLOSE_SECONDS
from buildlimits.timing import SYSTEM_CLOCK

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.nonblocking_child import ChildReaper
    from buildlimits.outcome_ports import OutcomeStorePort, StoreResult
    from buildlimits.timing import Clock

_REAP_INTERVAL_SECONDS = 0.01


@dc.dataclass(frozen=True, slots=True)
class StoreClose:
    """How closing the store writer ended.

    Attributes
    ----------
    stopped : bool
        Whether the writer confirmed that it stopped. ``False`` when it was
        still working at the bound, or its close raised; what it holds may
        then never be reported.
    close_raised : bool
        Whether closing it raised, which is a fault and not a bound that ran
        out.
    drained : bool
        Whether every finished result was read. ``False`` when reading them
        raised; those read before the failure were still handed over.
    """

    stopped: bool
    drained: bool
    close_raised: bool = False


class OutcomeResources:
    """Reap the statistics helper and close the store within a bound."""

    def __init__(  # ruff: ignore[too-many-parameters] - one argument per injectable seam; pylint: disable=too-many-arguments
        self,
        reaper: ChildReaper,
        writer: OutcomeStorePort,
        clock: cabc.Callable[[], float],
        *,
        warn: cabc.Callable[[str], None] = lambda _line: None,
        timer: Clock = SYSTEM_CLOCK,
    ) -> None:
        """Bind the owned resources, the reaper's clock, sink and shutdown timer.

        ``clock`` is the supervisor's, which the reaper's deadlines are set on.
        ``timer`` bounds ``close``; it must advance by itself or when slept on,
        so it is not the supervisor's clock, which a test may hold still.
        """
        self._timer = timer
        self._warn = warn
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

    def close(
        self, timeout: float, take: cabc.Callable[[StoreResult], None]
    ) -> StoreClose:
        """Reap the helper, close the store, then hand over what it finished.

        Parameters
        ----------
        timeout : float
            The shutdown bound, capped at ``OUTCOME_CLOSE_SECONDS``.
        take : Callable[[StoreResult], None]
            Takes each writer result. One that raises does not stop the rest;
            one warning says how many raised. A drain that raises is warned
            about once too. Nothing raises out of this method.

        Returns
        -------
        StoreClose
            Whether the writer stopped, and whether all it finished was read.

        Examples
        --------
        ``close(1.0, take)`` returns within one second of a stuck writer.
        """
        wait = min(max(timeout, 0.0), OUTCOME_CLOSE_SECONDS)
        deadline = self._timer.now() + wait
        with contextlib.suppress(Exception):
            self._reap_until(deadline)
        is_stopped = False
        has_raised = False
        try:
            remaining = max(0.0, deadline - self._timer.now())
            is_stopped = self._writer.close(remaining)
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - shutdown goes on
            has_raised = True
            with contextlib.suppress(Exception):
                self._warn(
                    "cache outcomes: closing the store writer failed; "
                    "what it still holds may not be reported"
                )
        refused = 0
        is_drained = True
        try:
            for result in self._writer.take_results():
                try:
                    take(result)
                except Exception:  # ruff: ignore[catch-exception-or-base-exception] - take the rest
                    refused += 1
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - shutdown goes on
            is_drained = False
            with contextlib.suppress(Exception):
                self._warn(
                    "cache outcomes: not every store result could be read at shutdown"
                )
        if refused:
            with contextlib.suppress(Exception):
                self._warn(
                    f"cache outcomes: {refused} store result(s) could not be "
                    "reported at shutdown"
                )
        return StoreClose(
            stopped=is_stopped, drained=is_drained, close_raised=has_raised
        )

    def _reap_until(self, deadline: float) -> None:
        """Poll the reaper until it is empty or the shutdown deadline passes."""
        while True:
            self._reaper.poll(self._clock())
            if not self._reaper.active_count or self._timer.now() >= deadline:
                return
            self._timer.sleep(
                min(_REAP_INTERVAL_SECONDS, max(0.0, deadline - self._timer.now()))
            )


__all__ = ["OutcomeResources", "StoreClose"]
