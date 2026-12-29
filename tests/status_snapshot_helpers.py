"""Fixed host-free status values shared by projection tests."""

from buildlimits import status_snapshot
from buildlimits.admission_state import Counts
from buildlimits.recovery_outlook import Outlook, RecoverySnapshot
from buildlimits.recovery_policy import State


def idle_snapshot() -> status_snapshot.Snapshot:
    """Build a fresh idle local snapshot for generated projection cases.

    Returns
    -------
    status_snapshot.Snapshot
        Fixed admission and diagnostics without live host handles.
    """
    return status_snapshot.Snapshot(
        pool=status_snapshot.Pool(
            counts=Counts(0, 0, 0, 0, 0, 1, 0), device=None, backend="local"
        ),
        cache=status_snapshot.Cache(
            mode="direct",
            enabled=False,
            strays=(),
            fault=None,
            kind=None,
            attempts=0,
            action=None,
            fallback=False,
        ),
        recovery=RecoverySnapshot(
            10.0, State(), Outlook(automatic=False, opens_in=None, pending=False)
        ),
        lifecycle=status_snapshot.Lifecycle(
            healthy=True,
            closing=False,
            restarting=False,
            stop_stage="none",
            health_reason=None,
        ),
        queued=(),
        groups=(),
        diagnostics=status_snapshot.Diagnostics(
            descriptors={"open": None, "sampling_errno": 13},
        ),
    )
