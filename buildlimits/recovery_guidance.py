"""Operator guidance for a recovery transaction that exhausted its attempts.

``CacheRecovery`` retries each failing step with backoff and stops retrying at
``RECOVERY_FAILURE_LIMIT``, setting ``last_fault`` permanently visible. The
text here is what the operator is told at that moment, one paragraph per phase
that can fail, so the remediation matches the step that actually broke.

A transaction that cannot write its barrier or stop the cache keeps holding
every token, so its guidance names what to restore rather than what to release.
A restart that cannot be issued is different: accounting has already completed,
so its guidance is about the cache alone.
"""

import contextlib
import dataclasses as dc
import typing as typ

from buildlimits.cache_modes import is_detached_mode
from buildlimits.journal import log
from buildlimits.journal_priority import Priority
from buildlimits.recovery_policy import RECOVERY_FAILURE_LIMIT, State
from buildlimits.recovery_starvation import RECOVERY_STALE_DRAIN_SECONDS, starvation

if typ.TYPE_CHECKING:
    from buildlimits.metrics import MetricsPort
    from buildlimits.recovery_starvation import StarvationReading

GUIDANCE: dict[str, str] = {
    "quiescing": (
        "The recovery barrier could not be written, so the managed sccache "
        "service may restart while its work is unaccounted. Restore the "
        "supervisor's runtime directory and re-run build-limits-recover; "
        "tokens remain held."
    ),
    "stopping": (
        "The managed sccache service could not be stopped. Check the systemd "
        "user manager and the unit's state, then re-run build-limits-recover; "
        "any tokens still retained stay held until attribution covers the "
        "visible work with other cached groups or the service is verified "
        "stopped and empty, and stopping sccache by hand does not release them."
    ),
    "accounting": (
        "The managed sccache service could not be verified stopped and empty. "
        "Check the user manager and the service's control group, then re-run "
        "build-limits-recover; the restart barrier stays in place until the "
        "proof succeeds."
    ),
    "restarting": (
        "The managed sccache service could not be restarted, or its recovery "
        "barrier could not be removed, after its work was accounted for. "
        "Restore the supervisor's runtime directory and re-run "
        "build-limits-recover; admission has already released the retained "
        "tokens and is compiling directly until the service returns."
    ),
}


def report_exhaustion(phase: str, metrics: MetricsPort) -> None:
    """Journal and count a failed phase that has stopped retrying.

    Parameters
    ----------
    phase : str
        The transaction phase whose attempts were exhausted.
    metrics : MetricsPort
        Port for the recovery exhaustion counter; a transaction is meant to
        exhaust at most once, so a second count for the same one would be a
        bug this surface makes visible.
    """
    with contextlib.suppress(OSError):
        log(
            f"cache recovery needs operator action: {GUIDANCE[phase]}",
            priority=Priority.ERR,
        )
    metrics.emit("cache_recovery", recovery_exhaustions=1, phase=phase)


def report_failure(previous: State, failed: State, metrics: MetricsPort) -> None:
    """Count a failed attempt and journal only a changed failure reason.

    Parameters
    ----------
    previous : State
        State before the failed operation, used to deduplicate journal lines.
    failed : State
        Retry state after recording the failed operation.
    metrics : MetricsPort
        Port for attempt and exhaustion counters.
    """
    metrics.emit("cache_recovery", phase=failed.phase, recovery_attempts=1)
    if previous.last_fault != failed.last_fault:
        with contextlib.suppress(OSError):
            log(
                f"cache recovery: {ascii(failed.last_fault)[1:-1]}",
                priority=Priority.WARNING,
            )
    if failed.attempts == RECOVERY_FAILURE_LIMIT:
        report_exhaustion(failed.phase, metrics)


def report_deadline_stop(waited: float, phase: str, metrics: MetricsPort) -> None:
    """Journal and count a stop taken on the roots deadline, not the proof.

    The policy that decides the stop lives in :mod:`buildlimits.recovery_roots`
    and knows nothing of the journal; this is the boundary that words it.

    Parameters
    ----------
    waited : float
        Seconds compiler roots stayed visible with no cached group moving.
    phase : str
        The transaction phase the count is reported under.
    metrics : MetricsPort
        Port for the bounded ``recovery_roots_deadline_stops`` counter.
    """
    with contextlib.suppress(OSError):
        log(
            "cache recovery: stopping the managed cache with compiler roots "
            f"still visible after {waited:.0f}s with no cached group moving",
            priority=Priority.WARNING,
        )
    metrics.emit("cache_recovery", phase=phase, recovery_roots_deadline_stops=1)


@dc.dataclass(frozen=True, slots=True)
class StaleWarningDecision:
    """Whether the stale-hold warning is due and the next announcement state.

    Attributes
    ----------
    should_announce : bool
        Whether the caller should write the warning for this reading.
    is_announced : bool
        Whether this retained-drain run should be marked as announced.
    """

    should_announce: bool
    is_announced: bool


def warn_if_stale(
    reading: StarvationReading, *, is_announced: bool
) -> StaleWarningDecision:
    """Decide whether a stale run needs a warning without writing or mutation.

    An automatic opening writes its own warning. Without one (the manual
    policy, or no request waiting) a prolonged retention would stay at info
    and never reach ``journalctl -p warning``. A mode that owns no managed
    server has no recovery to speak of, so it is not announced.

    Parameters
    ----------
    reading : StarvationReading
        The one instant the trigger is judged against.
    is_announced : bool
        Whether this retained-drain run has already been announced.

    Returns
    -------
    StaleWarningDecision
        Whether to announce and the next per-run announcement state.

    Examples
    --------
    >>> from buildlimits.admission_state import Counts
    >>> from buildlimits.recovery_starvation import (
    ...     RECOVERY_STALE_DRAIN_SECONDS, StarvationReading,
    ... )
    >>> reading = StarvationReading(
    ...     cache_mode="sccache", policy="manual", cooling=0.0, now=1.0,
    ...     counts=Counts(1, 1, 0, 0, 1, 4, 0), fault_kind="live_work",
    ...     zero_visible_roots=False, drain_age=RECOVERY_STALE_DRAIN_SECONDS,
    ... )
    >>> warn_if_stale(reading, is_announced=False)
    StaleWarningDecision(should_announce=True, is_announced=True)
    """
    if reading.drain_age < RECOVERY_STALE_DRAIN_SECONDS:
        return StaleWarningDecision(should_announce=False, is_announced=False)
    is_silent = is_detached_mode(reading.cache_mode) and starvation(reading) is None
    should_announce = is_silent and not is_announced
    return StaleWarningDecision(
        should_announce=should_announce,
        is_announced=is_announced or should_announce,
    )
