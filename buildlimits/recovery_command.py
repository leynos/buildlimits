"""Translate a recovery command outcome into its status response.

The supervisor's request handler owns this projection. The driver reports
command acceptance independently of read-only status.
"""

import typing as typ

from buildlimits.recovery_view import RecoveryView

if typ.TYPE_CHECKING:
    from buildlimits.cache_recovery import CacheRecovery


def request_status(recovery: CacheRecovery, now: float) -> dict[str, object]:
    """Run a manual request and project its response at the same instant.

    Returns
    -------
    dict[str, object]
        Status and refusal, e.g. blocked names an unavailable manager.
    """
    outcome = recovery.request("manual", now)
    return RecoveryView.describe(recovery.view, now) | {"blocked": outcome.blocked}
