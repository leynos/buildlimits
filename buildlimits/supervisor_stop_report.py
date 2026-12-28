"""Report a supervisor stop that outlasts the drain timeout.

A graceful stop waits for every running compiler group and systemd never
bounds that wait (ADR 001, ADR 018), so the only protection against a stop
that silently hangs is to be loud about it. The schedule lives in
:mod:`buildlimits.stop_watch`; the supervisor starts that clock on stop
and calls :func:`report_due` from its tick. That command owns claim, render,
publication and queue notification. Queue transport details stay in
:mod:`buildlimits.supervisor_requests`. Keep :func:`waiting_line` beside
publication so wording and priority can be reviewed together. Rendering takes
a captured count snapshot and never advances the schedule.
"""

import contextlib
import typing as typ

from buildlimits import supervisor_requests
from buildlimits.journal import log
from buildlimits.journal_priority import Priority
from buildlimits.metrics_schema import MAX_COUNTER
from buildlimits.stop_watch import StopBounds, StopStage, StopWatch

if typ.TYPE_CHECKING:
    import collections.abc as cabc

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


def report_due(supervisor: Supervisor) -> None:
    """Claim and publish one due stop report, isolating every failure boundary.

    The command records claim faults and returns, so a secondary stop-report
    failure cannot replace an accounting failure already unwinding through the
    supervisor tick. Rendering and publication faults are recorded separately;
    a failed journal or metric write never prevents queued waiters being tried.
    """
    due = _claim_due(supervisor)
    if due is None:
        return
    stage, seconds = due
    _render_and_publish(supervisor, stage, seconds)
    try:
        failures = supervisor_requests.notify_waiters(
            supervisor.requests, supervisor.admission.queue, stage
        )
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        _record_failure(supervisor, "notify", type(error))
    else:
        if failures:
            _record_failure(supervisor, "notify", OSError, count=failures)


def _claim_due(supervisor: Supervisor) -> tuple[StopStage, float] | None:
    """Claim the next stage, containing expected clock and schedule faults.

    Returns
    -------
    tuple[StopStage, float] | None
        The claimed report, or no report after a quiet tick or recorded fault.
    """
    try:
        return claim_due_report(supervisor.stop_watch, supervisor.clock())
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        _record_failure(supervisor, "claim", type(error))
        return None


def _render_and_publish(
    supervisor: Supervisor, stage: StopStage, seconds: float
) -> None:
    """Render aggregate counts and publish them without owning queue delivery."""
    try:
        line = waiting_line(stage, seconds, supervisor.admission.counts())
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        _record_failure(supervisor, "render", type(error))
        return
    try:
        publish(stage, seconds, line, supervisor._metric)
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        _record_failure(supervisor, "publish", type(error))


def _record_failure(
    supervisor: Supervisor,
    reason: str,
    error_type: type[BaseException],
    *,
    count: int = 1,
) -> None:
    """Record one identifier-free stop-report failure independently twice."""
    with contextlib.suppress(Exception):
        log(
            f"stop report {reason} failed ({error_type.__name__})",
            priority=Priority.WARNING,
        )
    with contextlib.suppress(Exception):
        supervisor.metrics.emit(
            "stop_progress_failed",
            stop_progress_reason=reason,
            stop_progress_failure_count=min(count, MAX_COUNTER),
        )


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
