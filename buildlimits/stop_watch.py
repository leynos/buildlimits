"""Stage a long supervisor stop so that it is loud, never silent.

The watch is a pure clock-and-schedule object: it knows when a stop began and
when a report is due, and nothing about admission or the journal. The caller
reads the counts and writes the line.
"""

import dataclasses as dc
import enum
import typing as typ

from buildlimits import stop_bounds

if typ.TYPE_CHECKING:
    from buildlimits.admission_state import Counts


class StopStage(enum.Enum):
    """How far a stop has outlasted the drain timeout.

    Attributes
    ----------
    DRAINING
        Within the drain timeout; a normal graceful stop, reported to nobody.
    SLOW
        Past the drain timeout; reported at warning priority.
    BLOCKED
        Past the second bound; reported at error priority and named in status.
    """

    DRAINING = "draining"
    SLOW = "slow"
    BLOCKED = "blocked"


@dc.dataclass(frozen=True, slots=True)
class StopBounds:
    """The three durations that stage a stop.

    Parameters
    ----------
    warn_after : float
        Seconds after which the stop is slow; the drain timeout.
    blocked_after : float
        Seconds after which the stop is blocked.
    interval : float
        Seconds between reports once the stop is slow.
    """

    warn_after: float
    blocked_after: float
    interval: float

    @classmethod
    def from_drain_timeout(cls, drain_timeout_seconds: float) -> StopBounds:
        """Derive every bound from the one configured drain timeout.

        Returns
        -------
        StopBounds
            Bounds that move together when the drain timeout changes.
        """
        return cls(
            warn_after=drain_timeout_seconds,
            blocked_after=drain_timeout_seconds * stop_bounds.BLOCKED_FACTOR,
            interval=min(
                stop_bounds.MAX_REPORT_INTERVAL_SECONDS, drain_timeout_seconds / 2
            ),
        )

    def stage_at(self, elapsed: float) -> StopStage:
        """Classify a stop that has lasted ``elapsed`` seconds.

        Returns
        -------
        StopStage
            The stage; each boundary belongs to the later stage.
        """
        if elapsed >= self.blocked_after:
            return StopStage.BLOCKED
        if elapsed >= self.warn_after:
            return StopStage.SLOW
        return StopStage.DRAINING


@dc.dataclass(slots=True)
class StopWatch:
    """When a stop began and when its next report is due."""

    bounds: StopBounds
    started_at: float | None = None
    _next_report_at: float = 0.0
    _reported_stage: StopStage | None = None

    def begin(self, now: float) -> None:
        """Start the clock; a second stop request keeps the first start."""
        if self.started_at is None:
            self.started_at = now
            self._next_report_at = now + self.bounds.warn_after

    def elapsed(self, now: float) -> float | None:
        """Return how long the stop has lasted, or ``None`` outside a stop.

        Returns
        -------
        float | None
            Seconds since the first stop request.
        """
        return None if self.started_at is None else now - self.started_at

    def stage(self, now: float) -> StopStage | None:
        """Return the current stage, or ``None`` outside a stop.

        Returns
        -------
        StopStage | None
            The stage at ``now``.
        """
        elapsed = self.elapsed(now)
        return None if elapsed is None else self.bounds.stage_at(elapsed)

    def report_due(self, now: float) -> StopStage | None:
        """Take the report due at ``now``, scheduling the next one.

        Returns
        -------
        StopStage | None
            ``SLOW`` or ``BLOCKED`` when a report is due, otherwise ``None``.
        """
        stage = self.stage(now)
        if stage is None or stage is StopStage.DRAINING:
            return None
        if stage is self._reported_stage and now < self._next_report_at:
            return None
        self._reported_stage = stage
        self._next_report_at = now + self.bounds.interval
        return stage


def waiting_line(stage: StopStage, seconds: float, counts: Counts) -> str:
    """Word what a long stop is waiting for, using counts only.

    Returns
    -------
    str
        One line without request or group identifiers.
    """
    label = "stop blocked" if stage is StopStage.BLOCKED else "stop slow"
    return (
        f"{label}: waiting {seconds:.0f}s for {counts.running} running, "
        f"{counts.draining} draining and {counts.server_drain} server-drain "
        f"group(s) holding {counts.held} token(s); see build-limits-status"
    )
