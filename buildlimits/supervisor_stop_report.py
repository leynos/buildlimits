"""Report a supervisor stop that outlasts the drain timeout.

A graceful stop waits for every running compiler group and systemd never
bounds that wait (ADR 001, ADR 018), so the only protection against a stop
that silently hangs is to be loud about it. The schedule lives in
:mod:`buildlimits.stop_watch`; this module starts its clock when a stop is
honoured and writes the line it says is due.
"""

import contextlib
import typing as typ

from buildlimits.journal import log
from buildlimits.journal_priority import Priority
from buildlimits.replies import Queued
from buildlimits.stop_watch import StopBounds, StopStage, StopWatch

if typ.TYPE_CHECKING:
    from buildlimits.admission_state import Counts
    from buildlimits.config import SupervisorConfig
    from buildlimits.supervisor import Supervisor

_PRIORITY = {StopStage.SLOW: Priority.WARNING, StopStage.BLOCKED: Priority.ERR}


def new_watch(settings: SupervisorConfig) -> StopWatch:
    """Build the stop watch whose stages follow the configured drain timeout.

    Returns
    -------
    StopWatch
        A watch that has not begun.
    """
    return StopWatch(StopBounds.from_drain_timeout(settings.drain_timeout_seconds))


def begin(supervisor: Supervisor) -> None:
    """Start the stop clock; a second stop request keeps the first start."""
    supervisor.stop_watch.begin(supervisor.clock())
    stage = supervisor.stop_watch.stage(supervisor.clock())
    if stage is not None:
        notify_waiters(supervisor, stage)


def emit_due_report(supervisor: Supervisor, now: float) -> None:
    """Write the stop report when the schedule says one is due.

    The line names counts only, never a request or group identifier.
    """
    watch = supervisor.stop_watch
    stage = watch.claim_due_stage(now)
    if stage is None:
        return
    seconds = watch.elapsed(now)
    if seconds is None:
        return
    line = waiting_line(stage, seconds, supervisor.admission.counts())
    # Losing a diagnostic destination must never change ownership or admission.
    with contextlib.suppress(OSError):
        log(line, priority=_PRIORITY[stage])
    supervisor._metric("stop_progress", stop_stage=stage.value, stop_seconds=seconds)
    notify_waiters(supervisor, stage)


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


def notify_waiters(supervisor: Supervisor, stage: StopStage) -> None:
    """Keep queued adapters informed while the supervisor retains ownership."""
    for position, request_id in enumerate(supervisor.admission.queue):
        with contextlib.suppress(OSError):
            supervisor.requests.notify(request_id, Queued(position, stage.value))
