"""Publish recovery failure and deadline observations to journal and metrics.

The effect driver calls these reporters after policy has decided the outcome.
Guidance wording and stale-warning decisions live in recovery_guidance.
"""

import contextlib
import typing as typ

from buildlimits.journal import log
from buildlimits.journal_priority import Priority
from buildlimits.metrics import gauge_fields
from buildlimits.recovery_guidance import GUIDANCE
from buildlimits.recovery_policy import (
    RECOVERY_FAILURE_LIMIT,
    Accepted,
    Plan,
    Result,
    State,
)

if typ.TYPE_CHECKING:
    from buildlimits.admission_state import Counts
    from buildlimits.metrics import MetricsPort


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


def report_failure(
    failed: State,
    metrics: MetricsPort,
    *,
    previous_text: str | None,
    diagnostic_text: str | None,
) -> None:
    """Count a failed attempt and journal only a changed failure reason.

    Parameters
    ----------
    previous_text : str | None
        Prior adapter diagnostic, used to deduplicate journal lines.
    diagnostic_text : str | None
        Current adapter diagnostic, capped only when rendering.
    failed : State
        Retry state after recording the failed operation.
    metrics : MetricsPort
        Port for attempt and exhaustion counters.
    """
    metrics.emit("cache_recovery", phase=failed.phase, recovery_attempts=1)
    previous = None if previous_text is None else previous_text[:400]
    current = None if diagnostic_text is None else diagnostic_text[:400]
    if previous != current:
        with contextlib.suppress(OSError):
            log(
                f"cache recovery: {ascii(current)[1:-1]}",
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


def report_stale(drain_age: float) -> None:
    """Publish the selected stale-retention warning."""
    with contextlib.suppress(OSError):
        log(
            "tokens have been held for visible cache work for "
            f"{drain_age:.0f}s and no recovery is opening for them",
            priority=Priority.WARNING,
        )


def report_opening(trigger: str, reason: str, marker: str) -> None:
    """Publish the selected opening and its observed trigger."""
    with contextlib.suppress(OSError):
        why = f" ({reason})" if reason else ""
        log(
            f"{trigger} recovery of the managed cache{why}: writing the "
            f"restart barrier {marker}",
            priority=Priority.WARNING,
        )


def report_completion(
    plan: Plan, result: Result, counts: Counts, metrics: MetricsPort
) -> None:
    """Publish completion after policy effects, preserving failure counters."""
    if isinstance(result, Accepted):
        if plan.operation == "retire":
            with contextlib.suppress(OSError):
                log(
                    "cache recovery: attribution returned every retained "
                    "token; the cache was not stopped"
                )
    else:
        metrics.emit("cache_recovery", phase=plan.state.phase, recovery_failures=1)
    metrics.emit(
        "cache_recovery", **gauge_fields(counts), phase="idle", recovery_completions=1
    )
