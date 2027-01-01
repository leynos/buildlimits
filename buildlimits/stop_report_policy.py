"""Render aggregate counts for staged stop reports with operator guidance.

The publication adapter assigns priority and writes the completed line.
"""

import typing as typ

from buildlimits.stop_watch import StopStage

if typ.TYPE_CHECKING:
    from buildlimits.admission_state import Counts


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
