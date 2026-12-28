"""Report a supervisor stop that outlasts the drain timeout.

A graceful stop waits for every running compiler group and systemd never
bounds that wait (ADR 001, ADR 018), so the only protection against a stop
that silently hangs is to be loud about it. The schedule lives in
:mod:`buildlimits.stop_watch`; the supervisor starts that clock on stop
and composes the claim, rendering and publication steps here. Queue updates
belong to the requester boundary. Keep waiting_line beside publication so
the journal wording and priority for each stage can be reviewed together.
Rendering takes a captured count snapshot and never advances the schedule.
"""

import contextlib
import typing as typ

from buildlimits.journal import log
from buildlimits.journal_priority import Priority
from buildlimits.stop_watch import StopBounds, StopStage, StopWatch

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission_state import Counts
    from buildlimits.config import SupervisorConfig

_PRIORITY = {StopStage.SLOW: Priority.WARNING, StopStage.BLOCKED: Priority.ERR}


def new_watch(settings: SupervisorConfig) -> StopWatch:
    """Build the stop watch whose stages follow the configured drain timeout.

    Returns
    -------
    StopWatch
        A watch that has not begun.
    """
    return StopWatch(StopBounds.from_drain_timeout(settings.drain_timeout_seconds))


def claim_due_report(watch: StopWatch, now: float) -> tuple[StopStage, float] | None:
    """Claim the due stage and measure it at the same clock instant.

    Returns
    -------
    tuple[StopStage, float] | None
        Stage and elapsed seconds, or no report on a quiet tick.
    """
    stage = watch.claim_due_stage(now)
    if stage is None:
        return None
    seconds = watch.elapsed(now)
    return None if seconds is None else (stage, seconds)


def publish(
    stage: StopStage,
    seconds: float,
    line: str,
    metric: cabc.Callable[..., None],
) -> None:
    """Publish the counts-only line and metric independently of queue progress."""
    with contextlib.suppress(OSError):
        log(line, priority=_PRIORITY[stage])
    with contextlib.suppress(OSError):
        metric("stop_progress", stop_stage=stage.value, stop_seconds=seconds)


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
