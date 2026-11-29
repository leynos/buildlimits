"""Release server-drain tokens from one attributed reading.

The decision and the command are separate. :func:`drain_decision` reads the
cache and the admission ledger and returns what should happen without writing
anything; :func:`release_drained_tokens` applies that decision, including the
admission release, metrics, journal and retry state. :class:`DrainState` holds
the probe's mutable bookkeeping, so the command mutates an explicit object
rather than private fields of the watch.

The capacity rule itself lives in :mod:`buildlimits.server_release`; this
module owns the reading, the retention wording and the bounded retry policy.
"""

import contextlib
import dataclasses as dc
import typing as typ

from buildlimits import server_release
from buildlimits.admission import GroupState, ReturnToken
from buildlimits.cache_backend import CacheError, DrainObservation, LiveCacheWorkError
from buildlimits.cache_modes import mode_name
from buildlimits.drain_guidance import (
    FAULT_PREFIXES,
    MANDATORY_ACTIONS,
    PENDING_LIVE_WORK_ACTION,
    FaultKind,
    classify,
    journal_prefix,
)
from buildlimits.journal import log
from buildlimits.metrics import gauge_fields

if typ.TYPE_CHECKING:
    from buildlimits.admission import Effect
    from buildlimits.server_watch import ServerWatch


DRAIN_FAILURE_LIMIT = 8
DRAIN_RETRY_SECONDS = 30.0


@dc.dataclass(slots=True)
class DrainState:
    """The drain probe's bookkeeping, separate from admission state.

    Attributes
    ----------
    fault : str or None
        The latest retention or failure reason shown in status.
    kind : FaultKind or None
        Its classification.
    attempts : int
        Consecutive failed drain checks.
    action_kind : FaultKind or None
        The fault whose operator guidance is installed.
    journaled_action : str or None
        The last guidance journaled, for deduplication.
    next_poll : float
        Monotonic instant before which the probe does not run again.
    fault_roots : int or None
        Visible roots the latest live-work fault established.
    load_unknown : bool
        Whether the last reading failed.
    """

    fault: str | None = None
    kind: FaultKind | None = None
    attempts: int = 0
    action_kind: FaultKind | None = None
    journaled_action: str | None = None
    next_poll: float = 0.0
    fault_roots: int | None = None
    load_unknown: bool = False


@dc.dataclass(frozen=True, slots=True)
class DrainDecision:
    """The read-only result of one drain probe.

    Attributes
    ----------
    reading : DrainObservation
        The visible work and stopped-empty proof the probe established.
    owners : int
        Cached groups that may still own a visible compiler tree.
    release_count : int
        Server-drain groups the capacity rule selects for release.
    remaining : bool
        Whether any server-drain group stays held after the release.
    retention : str or None
        The status reason for the remaining hold, or ``None`` when every
        selected token returns.
    """

    reading: DrainObservation
    owners: int
    release_count: int
    remaining: bool
    retention: str | None


def drain_decision(watch: ServerWatch) -> DrainDecision:
    """Read the cache and decide what its visible work releases.

    This function writes nothing: it reads the observation and the admission
    ledger, asks :func:`buildlimits.server_release.releasable`, and returns the
    decision for :func:`release_drained_tokens` to apply. A probe fault
    propagates unchanged so the command can record it.

    Returns
    -------
    DrainDecision
        The reading, the selected release count and the retention reason.
    """
    reading = watch.server.drain_observation()
    groups = list(watch.admission.groups.values())
    draining = [group for group in groups if group.state is GroupState.SERVER_DRAIN]
    owners = server_release.owner_count(groups)
    release_count = len(server_release.releasable(groups, reading.active_compiles))
    remaining = release_count < len(draining)
    retention = _retention_message(watch, reading, owners) if remaining else None
    return DrainDecision(reading, owners, release_count, remaining, retention)


def release_drained_tokens(watch: ServerWatch) -> list[Effect]:
    """Apply one drain reading and return the tokens it releases.

    A live server is read rather than refused. Its visible compiler trees are
    attributed by capacity to the cached groups that can still own them, so a
    token held for an ended group returns once the visible count fits within
    what the other cached groups can cover, without waiting for the whole
    server to go idle and without a stop. A stopped-and-empty service still
    provides the strict proof that no accepted request can start work, and
    releases every token it covers.

    Returns
    -------
    list[Effect]
        The returns admission decides on, or nothing while no token waits
        or the reading cannot be trusted.
    """
    waiting = any(
        group.state is GroupState.SERVER_DRAIN
        for group in watch.admission.groups.values()
    )
    if not waiting:
        _clear_drain_fault(watch)
        return []
    if watch.clock() < watch.drain.next_poll:
        return []
    try:
        decision = watch.drain_metrics.call(
            "accounted_cache",
            lambda: drain_decision(watch),
            pending=lambda decision: decision.reading.active_compiles > 0,
        )
    except CacheError as error:
        _load_state(watch, unknown=True)
        _record_drain_fault(watch, error)
        return []
    return _apply_decision(watch, decision)


def _apply_decision(watch: ServerWatch, decision: DrainDecision) -> list[Effect]:
    """Apply a decision's release, metrics, journal and retention state.

    A successful probe retires the retry budget a faulted manager spent. The
    retention message is kept for a live reading that still leaves tokens
    held, so the journal records the withholding once per change rather than
    once per poll.

    Returns
    -------
    list[Effect]
        The returns admission decides on for ``decision``.
    """
    _load_state(watch, unknown=False)
    _retire_query_state(watch)
    effects = watch.admission.server_activity(decision.reading.active_compiles)
    released = sum(isinstance(effect, ReturnToken) for effect in effects)
    if released:
        watch.metrics.emit(
            "server_drain_released",
            **gauge_fields(watch.admission.counts()),
            released=released,
        )
        _journal_release(watch, decision, released)
    if decision.remaining:
        if released:
            # The remaining groups start a fresh stale proof rather than
            # inheriting the age of a group this reading released.
            watch.drain_age.reset()
        _record_retention(watch, decision)
    else:
        if released:
            # The retained set is empty, so a later drain starts its own stale
            # proof rather than inheriting this one's age.
            watch.drain_age.reset()
        _clear_drain_fault(watch)
    return effects


def _retire_query_state(watch: ServerWatch) -> None:
    """Forget a failed probe's retry budget after a successful reading."""
    watch.drain.attempts = 0
    watch.drain.action_kind = None
    watch.drain.journaled_action = None
    watch.drain.next_poll = 0.0


def _retention_message(
    watch: ServerWatch, reading: DrainObservation, owners: int
) -> str:
    """Word the status reason a live or stopped cache still retains work.

    Returns
    -------
    str
        The retention reason for the status document.
    """
    if reading.is_verified_empty:
        return (
            "retained detached work: the cache is stopped and empty but "
            "server-drain tokens remain"
        )
    return (
        f"retained detached work: {reading.active_compiles} visible "
        f"compiler root(s) in the live {mode_name(watch.cache_mode)} "
        f"server, beyond the {owners} cached group(s) that may own them"
    )


def _record_retention(watch: ServerWatch, decision: DrainDecision) -> None:
    """Record why tokens remain held and carry the root count to the trigger.

    The decision is a success, so it does not count as a failed attempt. It
    does install the live-work guidance, so status can name who must act when
    automatic recovery is not pending; while one is pending the guidance keeps
    the fallback wording that tells the operator to wait.
    """
    fault = decision.retention or _retention_message(
        watch, decision.reading, decision.owners
    )
    changed = fault != watch.drain.fault or watch.drain.kind != "live_work"
    watch.drain.fault = fault
    watch.drain.kind = "live_work"
    # The guidance depends on whether automatic recovery is pending: the
    # fallback wording while it is, the operator command otherwise. Manual
    # policy and an exhausted outlook both make it the operator's call.
    watch.drain.action_kind = "live_work"
    watch.drain.fault_roots = decision.reading.active_compiles
    if changed:
        with contextlib.suppress(OSError):
            log(f"{FAULT_PREFIXES['live_work']}{fault}")


def _journal_release(
    watch: ServerWatch,
    decision: DrainDecision,
    released: int,
) -> None:
    """Record the attribution that returned the tokens, not a false proof."""
    name = mode_name(watch.cache_mode)
    reading = decision.reading
    if reading.is_verified_empty:
        detail = f"{name} service verified stopped and empty"
    else:
        detail = (
            f"{name} attribution: {reading.active_compiles} visible compiler "
            f"root(s), {decision.owners} cached group(s) may own them"
        )
    with contextlib.suppress(OSError):
        log(f"{detail}; {released} drain token(s) may return")


def _record_drain_fault(watch: ServerWatch, error: CacheError) -> None:
    """Keep unknown work accounted for and deduplicate drain diagnostics."""
    kind = classify(error)
    retained = kind == "live_work"
    detail = ascii(str(error)[:400])[1:-1]
    fault = f"retained detached work: {detail}" if retained else detail
    watch.drain.attempts += 1
    changed = fault != watch.drain.fault or kind != watch.drain.kind
    watch.drain.fault = fault
    watch.drain.kind = kind
    match error:
        case LiveCacheWorkError(roots=roots):
            watch.drain.fault_roots = roots
        case _:
            watch.drain.fault_roots = None
    if changed:
        with contextlib.suppress(OSError):
            log(f"{FAULT_PREFIXES[kind]}{fault}")
    if watch.drain.attempts >= DRAIN_FAILURE_LIMIT:
        watch.drain.next_poll = watch.clock() + DRAIN_RETRY_SECONDS
        watch.drain.action_kind = kind
        _journal_recovery_action(watch)


def recovery_action(watch: ServerWatch) -> str | None:
    """Return the guidance for the current fault, once its retries are spent.

    Read live rather than stored, because whether the operator is needed
    changes while the fault stands: a live-work fault is the supervisor's
    to recover while its own recovery is pending, and the operator's once
    that cannot happen.

    Returns
    -------
    str | None
        The guidance, or ``None`` before the retries are exhausted.
    """
    if watch.drain.action_kind is None:
        return None
    if recovery_action_is_fallback(watch):
        return PENDING_LIVE_WORK_ACTION
    return MANDATORY_ACTIONS[watch.drain.action_kind]


def recovery_action_is_fallback(watch: ServerWatch) -> bool:
    """Whether the operator command is only a fallback for the supervisor.

    Returns
    -------
    bool
        True only for a live-work fault whose automatic recovery is
        pending. A manager or stopped-populated fault, the manual policy
        and exhausted attempts all answer False.
    """
    return watch.drain.action_kind == "live_work" and watch.automatic_recovery_pending()


def _journal_recovery_action(watch: ServerWatch) -> None:
    """Journal the guidance once per wording, not once per retry."""
    action = recovery_action(watch)
    if action is None or action == watch.drain.journaled_action:
        return
    watch.drain.journaled_action = action
    prefix = journal_prefix(is_fallback=recovery_action_is_fallback(watch))
    with contextlib.suppress(OSError):
        log(f"{prefix}: {action}")


def zero_visible_roots(watch: ServerWatch) -> bool:
    """Whether the current live-work fault proved zero visible compiler roots.

    Returns
    -------
    bool
        True only for a live-work fault whose root count was established
        as zero. An unknown count and a manager fault both answer False,
        so the automatic trigger cannot act on an unproven reading.
    """
    return watch.drain.kind == "live_work" and watch.drain.fault_roots == 0


def roots_are_visible(watch: ServerWatch) -> bool:
    """Whether the current live-work fault established a visible root.

    Returns
    -------
    bool
        True only for a live-work fault whose root count was established
        as positive; an unknown count answers False, as it does for the
        zero-root proof, so neither proof is ever guessed.
    """
    roots = watch.drain.fault_roots
    return watch.drain.kind == "live_work" and roots is not None and roots > 0


def _clear_drain_fault(watch: ServerWatch) -> None:
    """End the query fault only after a successful check or no waiting work."""
    watch.drain.fault = None
    watch.drain.kind = None
    watch.drain.attempts = 0
    watch.drain.action_kind = None
    watch.drain.journaled_action = None
    watch.drain.next_poll = 0.0
    watch.drain.fault_roots = None


def _load_state(watch: ServerWatch, *, unknown: bool) -> None:
    """Emit one transition per change in server-load readability."""
    if unknown != watch.drain.load_unknown:
        watch.drain.load_unknown = unknown
        watch.metrics.emit(
            "cache_load_unknown",
            **gauge_fields(watch.admission.counts()),
            load_unknown=unknown,
        )
