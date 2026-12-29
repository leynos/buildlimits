"""Select cancellation effects without mutating admission or its groups."""

import typing as typ

from buildlimits.admission_state import GroupState
from buildlimits.effects import Effect, NotifyQueued, Terminate

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission_state import Group


def cancellation_effects(
    groups: cabc.Iterable[Group], queue: cabc.Iterable[int]
) -> list[Effect]:
    """Describe terminations and surviving positions for an admitted cohort.

    Returns
    -------
    list[Effect]
        Group terminations followed by one queue-position update.
    """
    return [
        Terminate(group.group_id)
        for group in groups
        if group.state is GroupState.RUNNING
    ] + [NotifyQueued(request, index) for index, request in enumerate(queue)]
