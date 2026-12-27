"""The outcome shell's bounded status projections.

``describe`` combines recorder counters without changing recorder state.
``retention`` forwards the archiver's own document, assembled from the
supervisor's settings and the writer's live counters. These read-only views
stay outside the recorder transitions.
"""

import typing as typ

from buildlimits import supervisor_outcome_setup

if typ.TYPE_CHECKING:
    from buildlimits.outcome_ports import OutcomeStorePort
    from buildlimits.outcome_shell_stats import OutcomeCounters
    from buildlimits.supervisor import Supervisor


def describe(*, enabled: bool, counters: OutcomeCounters) -> dict[str, object]:
    """Build the bounded status payload for one active outcome shell.

    Returns
    -------
    dict[str, object]
        The enabled marker and privacy-safe counters.
    """
    return {"enabled": enabled, **counters.describe()}


def retention(supervisor: Supervisor, writer: OutcomeStorePort) -> dict[str, object]:
    """Return the retention document, or a marker naming a failed read.

    Returns
    -------
    dict[str, object]
        ``limits`` and ``active``, or the bounded failure marker.
    """
    try:
        return supervisor_outcome_setup.retention_document(supervisor, writer)
    except Exception:  # ruff: ignore[catch-exception-or-base-exception] - a status read must not fail status.
        return {"limits": None, "active": None, "reason": "snapshot_unavailable"}
