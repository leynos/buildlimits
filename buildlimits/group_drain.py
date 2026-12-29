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


def advance(
    control: ScopeControl,
    records: cabc.Iterable[Deadline],
    draining: cabc.Container[str],
    now: float,
) -> list[str]:
    """Signal escalation and report verified emptiness in the same tick.

    For example, an empty observation for a running leader is never requested.
    A failed escalation leaves its deadline armed for the next tick.

    Returns
    -------
    list[str]
        Draining group identifiers with verified empty observations.
    """
    emptied = []
    for running in records:
        if running.kill_at is not None and now >= running.kill_at:
            control.signal_scope(running.group_id, force=True)
            running.kill_at = None
        if (
            running.group_id in draining
            and control.population(running.group_id) is Population.EMPTY
        ):
            emptied.append(running.group_id)
    return emptied
