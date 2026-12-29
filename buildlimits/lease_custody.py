"""Own strict custody eligibility, descriptor budgets and refusal vocabulary.

The placement adapter supplies a strict flag, control descriptor and arming
port. Transport maps socket and scope errors into the bounded domain refusals.
"""

import enum
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path


class CustodyRefusal(enum.StrEnum):
    """Bounded reasons why a producer did not accept strict custody."""

    REFUSED = "lease_custody_refused"
    TIMED_OUT = "lease_custody_timeout"
    UNAVAILABLE = "lease_custody_unavailable"

    @property
    def message(self) -> str:
        """Fixed operator diagnostic associated with this refusal."""
        return {
            CustodyRefusal.REFUSED: "lease custody refused",
            CustodyRefusal.TIMED_OUT: "lease custody timed out",
            CustodyRefusal.UNAVAILABLE: "lease custodian unavailable",
        }[self]


def arm_request_custody(
    scope: Path,
    control_fd: int | None,
    *,
    strict: bool,
    arm: cabc.Callable[[Path, int], CustodyRefusal | None],
) -> CustodyRefusal | None:
    """Arm a request's strict custody right before its child is released.

    Returns
    -------
    CustodyRefusal | None
        Bounded refusal, or ``None`` for ordinary or acknowledged custody.
    """
    if not strict:
        return None
    if control_fd is None:
        return CustodyRefusal.REFUSED
    return arm(scope, control_fd)


def descriptor_count(target_count: int, *, strict: bool) -> int:
    """Count inherited rights, e.g. three targets plus custody requires four.

    Returns
    -------
    int
        Compiler targets plus the separate strict custody control right.
    """
    return target_count + int(strict)


def cache_permitted(*, cacheable: bool, strict: bool) -> bool:
    """Allow detached caching, e.g. a strict request always returns False.

    Returns
    -------
    bool
        Whether a cacheable request may use a detached cache.
    """
    return cacheable and not strict
