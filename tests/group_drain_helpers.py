"""Exercise the explicit drain ports using the resource owner's order."""

import typing as typ

from buildlimits import group_drain

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.group_control import Deadline, ScopeControl


def advance_drain(
    control: ScopeControl,
    records: cabc.Iterable[Deadline],
    draining: cabc.Container[str],
    now: float,
) -> list[str]:
    """Compose escalation and emptiness probes while preserving their call order.

    Returns
    -------
    list[str]
        Only groups whose scopes were observed empty.
    """
    emptied = []
    for running in records:
        group_drain.escalate(control, running, now)
        if group_drain.is_empty(control, running, draining):
            emptied.append(running.group_id)
    return emptied
