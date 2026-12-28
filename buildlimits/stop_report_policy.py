"""Pure wording and journal-priority policy for staged stop reports.

The command unit in :mod:`buildlimits.supervisor_stop_report` claims stages
and delegates the counts-only line and priority decision here. Publication
adapters use :func:`priority_for` so journal policy has one owner.
"""

import typing as typ

from buildlimits.journal_priority import Priority
from buildlimits.stop_watch import StopStage

if typ.TYPE_CHECKING:
    from buildlimits.admission_state import Counts

_PRIORITY = {StopStage.SLOW: Priority.WARNING, StopStage.BLOCKED: Priority.ERR}


def priority_for(stage: StopStage) -> Priority:
    """Return the journal priority assigned to one report stage.

    Returns
    -------
    Priority
        The warning priority for slow, or error priority for blocked.
    """
    return _PRIORITY[stage]


def waiting_line(stage: StopStage, seconds: float, counts: Counts) -> str:
    """Word what a long stop is waiting for, using aggregate counts only.

    Returns
    -------
    str
        One line without request or group identifiers.
    """
    label = "stop blocked" if stage is StopStage.BLOCKED else "stop slow"
    return (
        f"{label}: waiting {seconds:.0f}s for {counts.running} running, "
        f"{counts.draining} draining and {counts.server_drain} server-drain "
        f"group(s) holding {counts.held} token(s); see build-limits-status"
    )
