"""Release server-drain tokens from one attributed reading.

The decision and the command are separate. :func:`drain_decision` reads the
cache and the admission ledger and returns what should happen without writing
anything; :func:`release_drained_tokens` applies that decision, including the
admission release, metrics, journal and retry state. :class:`DrainState` holds
the probe's mutable bookkeeping, so the command mutates an explicit object
rather than private fields of the watch. Its ``settling_since`` mapping tracks
the start of each uninterrupted live surplus across readings. Only a verified
stopped-and-empty cache can bypass the five-second settle period.

The command acts only through
:class:`buildlimits.drain_ports.DrainCommandPorts`: the cache probe, the
admission ledger, the metrics and journal sinks, the clock and the retained
age. The status predicates live in :mod:`buildlimits.drain_status` and read
the same :class:`DrainState`.

The capacity rule lives in :mod:`buildlimits.server_release`; the retention
and release wording lives in :mod:`buildlimits.drain_guidance`. What remains
here is one policy: the one-second probe, its fault classification, the retry
budget and the release that acts once readings agree. Those pieces change
together whenever a fault kind or a probe rule changes, so a split by
presentation, retry and state would put one state machine in three modules
with no caller boundary between them.
"""

import dataclasses as dc
import typing as typ

from buildlimits import drain_guidance, drain_metrics, server_release
from buildlimits.admission import Group, GroupState
from buildlimits.cache_backend import CacheError, DrainObservation
from buildlimits.drain_faults import record_fault
from buildlimits.drain_guidance import FAULT_PREFIXES, FaultKind
from buildlimits.drain_ports import DrainFaultPorts
from buildlimits.journal_priority import Priority
from buildlimits.metrics import gauge_fields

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
    settling_since : SettleStarts
        For each server-drain group every successful reading has selected
        since, the monotonic instant the run of selections began. A failed
        reading or one that stops selecting a group ends its run.
    """

    fault: str | None = None
    kind: FaultKind | None = None
    attempts: int = 0
    action_kind: FaultKind | None = None
    journaled_action: str | None = None
    next_poll: float = 0.0
    fault_roots: int | None = None
    load_unknown: bool = False
    settling_since: server_release.SettleStarts = dc.field(default_factory=dict)


@dc.dataclass(frozen=True, slots=True)
class DrainDecision:
    """The read-only result of one drain probe.

    Attributes
    ----------
    reading : DrainObservation
        The visible work and stopped-empty proof the probe established.
    observed_at : float
        Monotonic time when the probe returned its reading.
    owners : int
        Cached groups that may still own a visible compiler tree.
    releases : tuple[Group, ...]
        The server-drain groups whose capacity surplus has settled, oldest
        first. The command releases exactly these groups, so it cannot
        recompute a different answer from admission state that has since moved.
    settling : SettleStarts
        Groups the capacity rule selects whose surplus has not yet held for the
        settle period, with the instant each run of selections began.
    remaining : bool
        Whether a server-drain group stays held because visible work exceeds
        what the owners cover, not merely because its surplus is settling.
    """

    reading: DrainObservation
    observed_at: float
    owners: int
    releases: tuple[Group, ...]
    settling: server_release.SettleStarts
    remaining: bool

    @property
    def release_reason(self) -> str:
        """The bounded proof behind a release on this reading."""
        return "verified_empty" if self.reading.is_verified_empty else "settled"

    @property
    def release_count(self) -> int:
        """The number of tokens the decision selects."""
        return len(self.releases)


def drain_decision(
    read: cabc.Callable[[], DrainObservation],
    groups: cabc.Sequence[Group],
    *,
    since: server_release.SettleStarts,
    clock: cabc.Callable[[], float],
) -> DrainDecision:
    """Decide what one cache reading releases from a group snapshot.

    This function writes nothing: it reads the observation and the admission
    ledger, asks :func:`buildlimits.server_release.releasable` which groups
    the reading's capacity spares, and asks
    :func:`buildlimits.server_release.settled` which of those have been spared
    for long enough. A verified stopped-and-empty service is the strict proof
    that no accepted request can start work, so it releases at once. A probe
    fault propagates unchanged so the command can record it.

    Parameters
    ----------
    read : Callable[[], DrainObservation]
        The cache probe, called once.
    groups : Sequence[Group]
        The admission ledger at the same instant as the reading.
    since : SettleStarts
        The settle periods the previous successful reading left running.
    clock : callable
        Sampled after the probe so manager latency cannot backdate a surplus.

    Returns
    -------
    DrainDecision
        The reading, the owner count, the settled releases and the groups
        still settling.
    """
    reading = read()
    now = clock()
    held = list(groups)
    draining = [group for group in held if group.state is GroupState.SERVER_DRAIN]
    owners = server_release.owner_count(held)
    selected = server_release.releasable(held, reading.active_compiles)
    settle = 0.0 if reading.is_verified_empty else server_release.RELEASE_SETTLE_SECONDS
    settlement = server_release.settled(selected, since, now=now, settle=settle)
    remaining = len(selected) < len(draining)
    return DrainDecision(
        reading, now, owners, settlement.releases, settlement.since, remaining
    )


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
            lambda: drain_decision(
                ports.probe.drain_observation,
                groups,
                since=state.settling_since,
                clock=ports.settlement_clock or ports.clock,
            ),
            pending=lambda decision: decision.reading.active_compiles > 0,
        )
    except CacheError as error:
        # An unknown load is not a low one, so it ends every settle period.
        drain_metrics.record_settlement(ports, state.settling_since, now=ports.clock())
        state.settling_since = {}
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
                clock=ports.settlement_clock or ports.clock,
                journal=ports.journal,
                automatic_recovery_pending=ports.automatic_recovery_pending,
            ),
        )
        return []
    return _apply_decision(state, decision, ports)


def _prepare_release(
    decision: DrainDecision,
    ports: DrainCommandPorts,
    elapsed: float,
) -> tuple[str | None, dict[str, int | float | str | bool]]:
    """Prepare wording and gauges before relinquishing current group identities.

    Returns
    -------
    tuple
        Prepared journal line and projected release fields.
    """
    released = len(decision.releases)
    line = (
        drain_guidance.release_line(
            decision.reading,
            owners=decision.owners,
            released=released,
            cache_name=ports.cache_name,
        )
        if released
        else None
    )
    counts = ports.ledger.counts()
    fields: dict[str, int | float | str | bool] = dict(gauge_fields(counts))
    fields.update(
        held=counts.held - released,
        server_drain=counts.server_drain - released,
        released=released,
        settle_seconds=elapsed,
        settling=len(decision.settling),
        settle_reason=decision.release_reason,
    )
    return line, fields


def _apply_decision(
    state: DrainState,
    decision: DrainDecision,
    ports: DrainCommandPorts,
) -> list[Effect]:
    """Apply a decision's release, metrics, journal and retention state.

    Preparation completes before settlement or ownership changes. Reporting
    follows the release, using only the validated current identities.

    Returns
    -------
    list[Effect]
        The returns admission decides on for ``decision``.
    """
    candidates = tuple(
        group
        for group in decision.releases
        if ports.ledger.groups.get(group.group_id) is group
        and group.state is GroupState.SERVER_DRAIN
    )
    validated = dc.replace(decision, releases=candidates)
    # Prepare policy once, then formatting, before changing settlement or ownership.
    # Only committed releases reach the prepared reporting below.
    settlement = server_release.prepare_settlement(
        state.settling_since,
        now=decision.observed_at,
        selection=server_release.Settlement(candidates, decision.settling),
        reason=decision.release_reason,
    )
    line, fields = _prepare_release(validated, ports, settlement.elapsed)
    fault = (
        drain_guidance.retention_message(
            decision.reading, owners=decision.owners, cache_name=ports.cache_name
        )
        if decision.remaining
        else None
    )
    drain_metrics.record_load_state(
        ports.metrics, ports.ledger.counts, state, unknown=False
    )
    _retire_query_state(state)
    released = len(candidates)
    if released:
        ports.drain_age.reset()
    if fault is not None:
        _record_retention(
            state,
            decision,
            journal=ports.journal,
            fault=fault,
        )
    elif decision.settling:
        # Keep the retained age, but an unsettled fall proves neither a
        # continuous visible-root run nor permission to stop immediately.
        state.fault_roots = None
    else:
        _clear_drain_fault(state)
    effects = ports.ledger.release_drained(candidates)
    state.settling_since = decision.settling
    drain_metrics.record_prepared_settlement(ports, settlement)
    if line is not None:
        drain_metrics.record_release(ports, fields, line)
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
    fault: str,
) -> None:
    """Record why tokens remain held and carry the root count to the trigger.

    The decision is a success, so it does not count as a failed attempt. It
    does install the live-work guidance, so status can name who must act when
    automatic recovery is not pending; while one is pending the guidance keeps
    the fallback wording that tells the operator to wait.
    """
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
        drain_metrics.deliver(
            lambda: journal.write(
                f"{FAULT_PREFIXES['live_work']}{fault}", priority=Priority.INFO
            )
        )


def _clear_drain_fault(state: DrainState) -> None:
    """End the query fault only after a successful check or no waiting work."""
    state.fault = None
    state.kind = None
    state.attempts = 0
    state.action_kind = None
    state.journaled_action = None
    state.next_poll = 0.0
    state.fault_roots = None
    state.settling_since = {}
