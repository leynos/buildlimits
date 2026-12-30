"""Recover lost control effects without inferring compiler completion.

Only the supervisor uses these operations. Admission remains the token owner;
the OS group port retains processes until their scopes are verified empty.
"""

import dataclasses as dc
import typing as typ

from buildlimits.admission import GroupState

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission import Admission, Effect, Group
    from buildlimits.effects import Exit
    from buildlimits.group_control import DrainControl, LeaderControl
    from buildlimits.outcome_request_label import RequestEvidence


def reap_leaders(
    groups: LeaderControl,
    admission: Admission,
    diagnose: cabc.Callable[[str], None],
    apply: cabc.Callable[[list[Effect]], None],
) -> None:
    """Account for every consumed exit before applying fallible diagnostics.

    Parameters
    ----------
    groups : LeaderControl
        OS group ownership and leader wait statuses.
    admission : Admission
        Token owner receiving every observed exit.
    diagnose : Callable[[str], None]
        Read the group's bounded setup diagnostic.
    apply : Callable[[list[Effect]], None]
        Schedule scope termination after the exit is recorded.

    Raises
    ------
    Exception
        The first diagnostic or effect failure, after processing the remaining
        observed exits. Admission still retains each token until scope emptiness.
    """  # ruff: ignore[extraneous-docstring-exception] - re-raises the captured port exception.
    ended = [
        (running.group_id, admission.leader_exited(running.group_id, exit_))
        for running, exit_ in groups.reap()
    ]
    failure: Exception | None = None
    for group_id, effects in ended:
        try:
            try:
                diagnose(group_id)
            finally:
                apply(effects)
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception] - process all consumed exits before surfacing the first fault.
            failure = failure or error
    if failure is not None:
        raise failure


def retry_termination(groups: LeaderControl, admission: Admission) -> None:
    """Reconcile lost termination effects for cancelled or draining scopes.

    Parameters
    ----------
    groups : LeaderControl
        OS process groups and their escalation deadlines.
    admission : Admission
        Explicit cancellation and draining state. Ordinary running groups and
        cached server-drain tokens never authorize termination here.
    """
    for group in admission.groups.values():
        if group.state not in {GroupState.RUNNING, GroupState.DRAINING}:
            continue
        if group.state is GroupState.DRAINING or group.cancelled:
            groups.retry_termination(group.group_id)


@dc.dataclass(frozen=True, slots=True)
class GroupEnding:
    """The cache-window facts captured before admission removes a group."""

    group_id: str
    is_cached: bool
    is_clean: bool
    evidence: RequestEvidence | None = None


@dc.dataclass(frozen=True, slots=True)
class EmptyPorts:
    """Admission and outcome callbacks, e.g. apply serves returned token effects."""

    lookup: cabc.Callable[[str], Group]
    emptied: cabc.Callable[[str], list[Effect]]
    apply: cabc.Callable[[list[Effect]], None]
    take_evidence: cabc.Callable[[str, Exit | None], RequestEvidence | None]


def empty_groups(
    draining: cabc.Set[str],
    control: DrainControl,
    ports: EmptyPorts,
) -> cabc.Iterator[GroupEnding]:
    """Remove verified empty scopes, then report their captured outcome facts.

    The frozen ending is read before ``group_emptied`` can delete its
    admission entry. The caller records each yielded ending immediately,
    before advancing the iterator to another group.

    Yields
    ------
    GroupEnding
        Facts captured before removal, after successful admission effects.
    """
    for group_id in control.signal_due_and_observe_empty(draining):
        group = ports.lookup(group_id)
        ending = GroupEnding(
            group_id,
            is_cached=group.cached,
            is_clean=not group.may_orphan_server_work,
            evidence=ports.take_evidence(group_id, group.exit),
        )
        control.remove(group_id)
        ports.apply(ports.emptied(group_id))
        yield ending
