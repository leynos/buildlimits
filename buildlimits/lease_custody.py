"""Select strict custody arming before releasing a held compiler (RFC 0004).

arm_request_custody consumes the adapter-side Pending request and delegates a
strict request's control right to lease_custody_transport.arm_custody. It
returns the transport's domain refusal without parsing environment offers or
changing descriptor flags. lease_offer validates offers and adapter_invocation
prepares descriptor inheritance before placement calls this policy.
"""

import typing as typ

from buildlimits.lease_custody_transport import CustodyRefusal, arm_custody

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.requesters import Pending


def arm_request_custody(
    entry: Pending,
    scope: Path,
    control_fd: int | None,
    *,
    arm: cabc.Callable[[Path, int], CustodyRefusal | None] = arm_custody,
) -> CustodyRefusal | None:
    """Arm a request's strict custody right before its child is released.

    Returns
    -------
    CustodyRefusal | None
        Bounded refusal, or ``None`` for ordinary or acknowledged custody.
    """
    if not entry.request.leased:
        return None
    if control_fd is None:
        return CustodyRefusal.REFUSED
    return arm(scope, control_fd)
