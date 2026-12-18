"""Read whether a released launch child managed to execute its compiler."""

import typing as typ

from buildlimits import launch
from buildlimits.journal import log
from buildlimits.journal_priority import Priority

if typ.TYPE_CHECKING:
    from buildlimits.groups import Groups


def exec_outcome(groups: Groups, group_id: str) -> tuple[int, str] | None:
    """Read the close-on-exec diagnostic of a released child, once.

    A compiler that could not start is a launch failure like the fork, scope
    and release failures :class:`~buildlimits.groups.Groups` reports, so its
    line is written at error priority.

    Parameters
    ----------
    groups : Groups
        Owner of the running groups and the selector watching their pipes.
    group_id : str
        The group whose error pipe is readable or whose leader ended.

    Returns
    -------
    tuple[int, str] | None
        The request and the reason its compiler failed to start, or ``None``
        when it started or the outcome was already read.
    """
    running = groups.running.get(group_id)
    if running is None or running.child.errors is None:
        return None
    message = launch.read_exec_outcome(
        running.child, before_close=groups.selector.unregister
    )
    if running.child.errors is not None or message is None:
        return None
    log(f"group {group_id}: {message}", priority=Priority.ERR)
    return running.request_id, message
