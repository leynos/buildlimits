"""Apply drain policy through the ``ScopeControl`` and ``Deadline`` contracts.

The policy uses the interfaces defined in :mod:`buildlimits.group_control`.
It neither owns Linux scope resources nor returns admission tokens.
"""

import typing as typ

from buildlimits.group_control import Population

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.group_control import Deadline, ScopeControl


def terminate(
    control: ScopeControl, running: Deadline, now: float, grace: float
) -> None:
    """Arm before signalling so even a failed signal cannot extend grace.

    For example, cancellation at 4 with grace 3 remains due at 7 on retry.
    """
    if running.kill_at is None:
        running.kill_at = now + grace
    control.signal_scope(running.group_id, force=False)


def escalate(control: ScopeControl, running: Deadline, now: float) -> None:
    """Signal an expired deadline once, retaining it if signalling fails."""
    if running.kill_at is not None and now >= running.kill_at:
        control.signal_scope(running.group_id, force=True)
        running.kill_at = None


def observe_empty_and_record_metric(
    control: ScopeControl, running: Deadline, draining: cabc.Container[str]
) -> bool:
    """Observe only draining scopes, emitting the control's empty-check metric.

    Returns
    -------
    bool
        Whether a draining scope has verified empty membership.

    Notes
    -----
    Propagates OSError from control operations and KeyError for a missing
    registry entry. These originate in collaborators. The ScopeControl
    protocol documents their Raises contract.
    """
    return (
        running.group_id in draining
        and control.record_population_check(
            lambda: control.population(running.group_id)
        )
        is Population.EMPTY
    )


def signal_due_and_observe_empty(
    control: ScopeControl,
    records: cabc.Iterable[Deadline],
    draining: cabc.Container[str],
    now: float,
) -> list[str]:
    """Escalate each due record before probing that record's draining scope.

    Returns
    -------
    list[str]
        Verified empty draining scopes, in registry order.

    Notes
    -----
    Propagates OSError from control operations and KeyError for a missing
    registry entry. These originate in collaborators. The ScopeControl
    protocol documents their Raises contract.
    """
    emptied = []
    for running in records:
        escalate(control, running, now)
        if observe_empty_and_record_metric(control, running, draining):
            emptied.append(running.group_id)
    return emptied
