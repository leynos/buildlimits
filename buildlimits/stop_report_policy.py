"""Pure wording and journal-priority policy for staged stop reports.

The command unit in :mod:`buildlimits.supervisor_stop_report` claims stages
and delegates the counts-only line and priority decision here. Publication
adapters use :func:`priority_for` to consult the shared journal rules.
"""

import typing as typ

from buildlimits.journal_priority import Priority, metric_priority
from buildlimits.stop_watch import StopStage

if typ.TYPE_CHECKING:
    from buildlimits.admission_state import Counts


def priority_for(stage: StopStage) -> Priority:
    """Return the journal priority assigned to one report stage.

    Returns
    -------
    Priority
        The journal rule for the matching stop progress metric.

    Raises
    ------
    KeyError
        A draining stop has no report.

    Examples
    --------
    >>> priority_for(StopStage.SLOW).name
    'WARNING'
    """
    if stage is StopStage.DRAINING:
        raise KeyError(stage)
    return metric_priority("stop_progress", {"stop_stage": stage.value})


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
