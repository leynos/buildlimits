"""Release server-drain tokens from one attributed reading.

The decision and the command are separate. :func:`drain_decision` reads the
cache and the admission ledger and returns what should happen without writing
anything; :func:`release_drained_tokens` applies that decision, including the
admission release, metrics, journal and retry state. :class:`DrainState` holds
the probe's mutable bookkeeping, so the command mutates an explicit object
rather than private fields of the watch.

The command acts only through
:class:`buildlimits.drain_ports.DrainCommandPorts`: the cache probe, the
admission ledger, the metrics and journal sinks, the clock and the retained
age. The status predicates live in :mod:`buildlimits.drain_status` and read
the same :class:`DrainState`.

The capacity rule lives in :mod:`buildlimits.server_release`; the retention
and release wording lives in :mod:`buildlimits.drain_guidance`. What remains
here is one policy: the one-second probe, its fault classification, the retry
budget and the release that acts on the same reading. Those pieces change
together whenever a fault kind or a probe rule changes, so a split by
presentation, retry and state would put one state machine in three modules
with no caller boundary between them.
"""

import dataclasses as dc
import typing as typ

from buildlimits import drain_guidance, drain_metrics, drain_status, server_release
from buildlimits.admission import Group, GroupState, ReturnToken
from buildlimits.cache_backend import CacheError, DrainObservation
from buildlimits.drain_faults import record_fault
from buildlimits.drain_guidance import FAULT_PREFIXES, FaultKind
from buildlimits.drain_ports import DrainFaultPorts
from buildlimits.journal_priority import Priority
from buildlimits.metrics import gauge_fields
from buildlimits.recovery_starvation import DrainEvidence

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission import Effect
    from buildlimits.drain_ports import DrainCommandPorts, JournalPort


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

    def recovery_observation(self) -> DrainEvidence:
        """Capture the probe classification and its zero-root evidence together.

        Returns
        -------
        DrainEvidence
            Fresh values, e.g. a manager fault cannot carry a zero-root proof.
        """
        return DrainEvidence(self.kind, drain_status.zero_visible_roots(self))


@dc.dataclass(frozen=True, slots=True)
class DrainDecision:
    """The read-only result of one drain probe.

    Attributes
    ----------
    reading : DrainObservation
        The visible work and stopped-empty proof the probe established.
    owners : int
        Cached groups that may still own a visible compiler tree.
    releases : tuple[Group, ...]
        The server-drain groups the capacity rule selects, oldest first. The
        command releases exactly these groups, so it cannot recompute a
        different answer from admission state that has since moved.
    remaining : bool
        Whether any server-drain group stays held after the release.
    """

    reading: DrainObservation
    owners: int
    releases: tuple[Group, ...]
    remaining: bool

    @property
    def release_count(self) -> int:
        """The number of tokens the decision selects."""
        return len(self.releases)


def drain_decision(
    read: cabc.Callable[[], DrainObservation],
    groups: cabc.Sequence[Group],
) -> DrainDecision:
    """Decide what one cache reading releases from a group snapshot.

    This function writes nothing: it reads the observation and the admission
    ledger, asks :func:`buildlimits.server_release.releasable`, and returns the
    decision for :func:`release_drained_tokens` to apply. A probe fault
    propagates unchanged so the command can record it.

    Parameters
    ----------
    read : Callable[[], DrainObservation]
        The cache probe, called once.
    groups : Sequence[Group]
        The admission ledger at the same instant as the reading.

    Returns
    -------
    DrainDecision
        The reading, the owner count and the selected releases.
    """
    reading = read()
    held = list(groups)
    draining = [group for group in held if group.state is GroupState.SERVER_DRAIN]
    owners = server_release.owner_count(held)
    releases = tuple(server_release.releasable(held, reading.active_compiles))
    remaining = len(releases) < len(draining)
    return DrainDecision(reading, owners, releases, remaining)


def release_drained_tokens(
    state: DrainState,
    ports: DrainCommandPorts,
) -> list[Effect]:
    """Apply one drain reading and return the tokens it releases.

    The command reads only the injected probe and ledger, and writes only
    through the injected metrics, journal and age ports. A live server is read
    rather than refused. Its visible compiler trees are attributed by capacity
    to the cached groups that can still own them, so a token held for an ended
    group returns once the visible count fits within what the other cached
    groups can cover, without waiting for the whole server to go idle and
    without a stop. A stopped-and-empty service still provides the strict proof
    that no accepted request can start work, and releases every token it
    covers.

    Parameters
    ----------
    state : DrainState
        The probe's mutable bookkeeping, updated in place.
    ports : DrainCommandPorts
        The narrow collaborators the command may use.

    Returns
    -------
    list[Effect]
        The returns admission decides on, or nothing while no token waits
        or the reading cannot be trusted.
    """
    waiting = any(
        group.state is GroupState.SERVER_DRAIN for group in ports.ledger.groups.values()
    )
    if not waiting:
        _clear_drain_fault(state)
        return []
    if ports.clock() < state.next_poll:
        return []
    groups = list(ports.ledger.groups.values())
    try:
        decision = ports.observer.call(
            "drain_probe",
            lambda: drain_decision(ports.probe.drain_observation, groups),
            pending=lambda decision: decision.reading.active_compiles > 0,
        )
    except CacheError as error:
        drain_metrics.record_load_state(
            ports.metrics,
            ports.ledger.counts,
            state,
            unknown=True,
        )
        record_fault(
            state,
            error,
            DrainFaultPorts(
                clock=ports.clock,
                journal=ports.journal,
                automatic_recovery_pending=ports.automatic_recovery_pending,
            ),
        )
        return []
    return _apply_decision(state, decision, ports)


def _apply_decision(
    state: DrainState,
    decision: DrainDecision,
    ports: DrainCommandPorts,
) -> list[Effect]:
    """Apply a decision's release, metrics, journal and retention state.

    A successful probe retires the retry budget a faulted manager spent. The
    retention message is kept for a live reading that still leaves tokens
    held, so the journal records the withholding once per change rather than
    once per poll.

    Parameters
    ----------
    state : DrainState
        The probe's mutable bookkeeping, updated in place.
    decision : DrainDecision
        The reading and the groups it selects.
    ports : DrainCommandPorts
        The narrow collaborators the command may use.

    Returns
    -------
    list[Effect]
        The returns admission decides on for ``decision``.
    """
    drain_metrics.record_load_state(
        ports.metrics,
        ports.ledger.counts,
        state,
        unknown=False,
    )
    _retire_query_state(state)
    effects = ports.ledger.release_drained(decision.releases)
    released = sum(isinstance(effect, ReturnToken) for effect in effects)
    if released:
        ports.metrics.emit(
            "server_drain_released",
            **gauge_fields(ports.ledger.counts()),
            released=released,
        )
        _journal_release(
            decision,
            released,
            journal=ports.journal,
            cache_name=ports.cache_name,
        )
    if decision.remaining:
        if released:
            # The remaining groups start a fresh stale proof rather than
            # inheriting the age of a group this reading released.
            ports.reset_drain_age()
        _record_retention(
            state,
            decision,
            journal=ports.journal,
            cache_name=ports.cache_name,
        )
    else:
        if released:
            # The retained set is empty, so a later drain starts its own stale
            # proof rather than inheriting this one's age.
            ports.reset_drain_age()
        _clear_drain_fault(state)
    return effects


def _retire_query_state(state: DrainState) -> None:
    """Forget a failed probe's retry budget after a successful reading."""
    state.attempts = 0
    state.action_kind = None
    state.journaled_action = None
    state.next_poll = 0.0


def _record_retention(
    state: DrainState,
    decision: DrainDecision,
    *,
    journal: JournalPort,
    cache_name: str,
) -> None:
    """Record why tokens remain held and carry the root count to the trigger.

    The decision is a success, so it does not count as a failed attempt. It
    does install the live-work guidance, so status can name who must act when
    automatic recovery is not pending; while one is pending the guidance keeps
    the fallback wording that tells the operator to wait.
    """
    fault = drain_guidance.retention_message(
        decision.reading,
        owners=decision.owners,
        cache_name=cache_name,
    )
    changed = fault != state.fault or state.kind != "live_work"
    state.fault = fault
    state.kind = "live_work"
    # The guidance depends on whether automatic recovery is pending: the
    # fallback wording while it is, the operator command otherwise. Manual
    # policy and an exhausted outlook both make it the operator's call.
    state.action_kind = "live_work"
    state.fault_roots = decision.reading.active_compiles
    if changed:
        # Routine on a busy host: a cancelled build leaves a compiler tree for
        # seconds. Past the stale limit the recovery machine warns, either by
        # opening for it or, when none can open, with its own once-only line.
        journal.write(f"{FAULT_PREFIXES['live_work']}{fault}", priority=Priority.INFO)


def _journal_release(
    decision: DrainDecision,
    released: int,
    *,
    journal: JournalPort,
    cache_name: str,
) -> None:
    """Record the attribution that returned the tokens, not a false proof."""
    line = drain_guidance.release_line(
        decision.reading,
        owners=decision.owners,
        released=released,
        cache_name=cache_name,
    )
    journal.write(line, priority=Priority.NOTICE)


def _clear_drain_fault(state: DrainState) -> None:
    """End the query fault only after a successful check or no waiting work."""
    state.fault = None
    state.kind = None
    state.attempts = 0
    state.action_kind = None
    state.journaled_action = None
    state.next_poll = 0.0
    state.fault_roots = None
