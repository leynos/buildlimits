"""Release server-drain tokens from one attributed reading.

The pure decision selects groups using server_release policy. The command
prepares settlement_transitions and drain_guidance before changing token
ownership, then delivers observations through drain_metrics. DrainCommandPorts
supplies the probe, ledger, sinks and distinct gate and settlement clocks.
DrainState retains uninterrupted selection times, fault classification and the
retry budget. Failed probes interrupt the interval. Only verified empty stopped
caches bypass settlement. Read-only status predicates live in drain_status.
"""

import dataclasses as dc
import typing as typ

from buildlimits import (
    drain_metrics,
    drain_transaction,
    server_release,
)
from buildlimits.admission import Group, GroupState
from buildlimits.cache_backend import CacheError, DrainObservation
from buildlimits.drain_faults import record_fault
from buildlimits.drain_ports import DrainFaultPorts

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission import Effect
    from buildlimits.drain_guidance import FaultKind
    from buildlimits.drain_ports import DrainCommandPorts


@dc.dataclass(slots=True)
class DrainState:
    """The drain probe's bookkeeping, separate from admission state.

    Settlement and faults deliberately share this per-watch lifetime. A failed
    read interrupts the interval and records its retry state together. A
    successful transaction commits ownership before assigning both captured
    values. One owner prevents independent reset lifecycles. Classification
    helpers receive only the interval mapping, never fault or retry fields.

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
        return server_release.release_proof(
            verified_empty=self.reading.is_verified_empty
        )

    @property
    def release_count(self) -> int:
        """The number of tokens the decision selects."""
        return len(self.releases)

    def still_selected(
        self, since: server_release.SettleStarts
    ) -> server_release.SettleStarts:
        """Keep only the settle periods that this reading did not interrupt.

        Parameters
        ----------
        since : SettleStarts
            The settle periods running before this reading.

        Returns
        -------
        SettleStarts
            The periods whose groups this reading selected again.
        """
        selected = self.settling.keys() | {group.group_id for group in self.releases}
        return {key: start for key, start in since.items() if key in selected}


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
        The ledger snapshot captured before the probe. Preparation validates object
        identity and drain state before releasing the selected groups, so a
        replaced or changed entry cannot use the older snapshot.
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
    proof = server_release.release_proof(verified_empty=reading.is_verified_empty)
    settlement = server_release.settled_from_proof(
        selected, since, now=now, proof=proof
    )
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
        _end_settlement(state, ports, cause="unselected")
        drain_transaction.clear_fault(state)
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
                clock=ports.settlement_clock,
            ),
            pending=lambda decision: decision.reading.active_compiles > 0,
        )
    except CacheError as error:
        _interrupt_failed_probe(state, error, ports)
        return []
    return _apply_decision(state, decision, ports)


def _end_settlement(
    state: DrainState,
    ports: DrainCommandPorts,
    *,
    cause: typ.Literal["failed", "unselected"],
) -> None:
    """End every settle period, then report the interruption.

    The periods end first, so a report that raises cannot leave an old start
    for a later reading to credit.
    """
    ended = state.settling_since
    state.settling_since = {}
    drain_transaction.report_interruption(
        ports.reporting, ended, ports.settlement_clock(), cause=cause
    )


def _interrupt_failed_probe(
    state: DrainState, error: CacheError, ports: DrainCommandPorts
) -> None:
    """Report an interrupted interval and explicitly assign failed-read state."""
    # An unknown load is not a low one, so it ends every settle period.
    _end_settlement(state, ports, cause="failed")
    drain_metrics.record_load_state(
        ports.metrics,
        ports.ledger.counts,
        was_unknown=state.load_unknown,
        unknown=True,
    )
    state.load_unknown = True
    record_fault(
        state,
        error,
        DrainFaultPorts(
            clock=ports.clock,
            journal=ports.journal,
            automatic_recovery_pending=ports.automatic_recovery_pending,
        ),
    )


def _apply_decision(
    state: DrainState, decision: DrainDecision, ports: DrainCommandPorts
) -> list[Effect]:
    """Apply explicit preparation, commitment, state and reporting phases.

    Returns
    -------
    list[Effect]
        The committed token returns, unaffected by diagnostic delivery failure.
    """
    # Fallible preparation precedes ownership changes. Reporting follows commitment.
    try:
        prepared = drain_transaction.prepare(state, decision, ports)
    except Exception:
        # A release that is still selected keeps its mature period for the retry.
        state.settling_since = decision.still_selected(state.settling_since)
        raise
    effects = drain_transaction.commit(ports, prepared)
    drain_transaction.assign_state(state, prepared)
    drain_transaction.report(ports.reporting, prepared)
    return effects
