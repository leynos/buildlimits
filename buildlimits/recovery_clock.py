"""Shared monotonic run clocks for recovery policy.

Two policies measure a run: the retained-drain age and the grace allowed to
visible compiler roots. Both remember when a run began, forget it when the run
breaks, and report the elapsed time. This module owns that shared arithmetic so
the two policies cannot drift apart.
"""

import dataclasses as dc


@dc.dataclass(slots=True)
class RunSince:
    """A monotonic start instant for a run that can break and restart.

    Attributes
    ----------
    since : float or None
        When the current run began, or ``None`` when no run is active.
    """

    since: float | None = None

    def reset(self) -> None:
        """Break the run."""
        self.since = None

    def record_run(self, *, is_running: bool, now: float) -> None:
        """Record whether the run continues.

        Parameters
        ----------
        is_running : bool
            Whether the condition that defines the run still holds.
        now : float
            Current monotonic time.
        """
        if not is_running:
            self.since = None
        elif self.since is None:
            self.since = now

    def elapsed(self, now: float) -> float:
        """Read the elapsed time without recording an observation.

        Parameters
        ----------
        now : float
            Current monotonic time.

        Returns
        -------
        float
            Seconds since the run began, or zero when none is running.
        """
        return 0.0 if self.since is None else now - self.since
