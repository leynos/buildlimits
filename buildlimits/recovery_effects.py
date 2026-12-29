"""Typed recovery effects selected by policy and interpreted by its driver.

These values carry no host handles. Their order preserves permission and
barrier rules across successful and failed recovery operations.
"""

import dataclasses as dc


@dc.dataclass(frozen=True, slots=True)
class ReleaseCache:
    """Release composition permission after an acknowledged restart."""


@dc.dataclass(frozen=True, slots=True)
class RestoreBarrier:
    """Restore protection after a failed, retryable retirement."""


@dc.dataclass(frozen=True, slots=True)
class ResetDrainAge:
    """Forget the retention run when automatic retirement finishes."""


@dc.dataclass(frozen=True, slots=True)
class Open:
    """Open a transaction with an observed trigger and diagnostic reason."""

    trigger: str
    reason: str = ""
    is_stale: bool = False


type Effect = ReleaseCache | RestoreBarrier | ResetDrainAge | Open
