"""Classify captured status facts before presentation.

Snapshot construction uses this pure adapter to classify one ledger observation.
Projection then reads the captured result, for example repeated JSON rendering
cannot reclassify readiness.
"""

import typing as typ

from buildlimits import admission_readiness

if typ.TYPE_CHECKING:
    from buildlimits.admission_readiness import AdmissionReadiness
    from buildlimits.status_snapshot import Snapshot


def classify(snapshot: Snapshot) -> AdmissionReadiness:
    """Classify captured facts, e.g. a closing ledger reports closing readiness.

    Returns
    -------
    AdmissionReadiness
        The admission decision for these immutable observations.
    """
    counts = snapshot.pool.counts
    recovery = snapshot.recovery
    return admission_readiness.classify(
        admission_readiness.ReadinessFacts(
            healthy=snapshot.lifecycle.healthy,
            closing=snapshot.lifecycle.closing,
            counts=counts,
            drain_fault_kind=snapshot.cache.kind,
            recovery_automatic=recovery.outlook.automatic,
            recovery_phase=recovery.state.phase,
            recovery_attempts=recovery.state.attempts,
            recovery_pending=recovery.outlook.pending,
        )
    )
