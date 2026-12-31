"""Drive the production drain sequence through a deterministic control port.

advance_drain delegates to buildlimits.group_drain over the
buildlimits.group_control contracts. test_group_lifecycle and
test_group_control_sequence use it to check policy and resource-owner ordering.
"""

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
    return group_drain.signal_due_and_observe_empty(control, records, draining, now)
