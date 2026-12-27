"""Bind a producer's existing locks to one compiler scope (RFC 0004).

The independent producer custodian owns the locks throughout. Only its private
control socket crosses the admission connection, outside compiler targets.
``read_handoff`` delegates validation to buildlimits.lease_offer before
``mark_handoff_close_on_exec`` changes inheritance flags. After placement,
``arm_request_custody`` selects strict requests for the arming exchange in
buildlimits.lease_custody_transport.
"""

import dataclasses as dc
import fcntl
import typing as typ

from buildlimits.lease_custody_transport import CustodyRefusal, arm_custody
from buildlimits.lease_fds import LEASE_FDS_VARIABLE
from buildlimits.lease_offer import (
    CONTROL,
    LEASES,
    inspect_descriptor_roles,
    parse_descriptor_offer,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.requesters import Pending


@dc.dataclass(frozen=True, slots=True)
class LeaseHandoff:
    """Validated hold-only rights, before inheritance flags are changed."""

    locks: tuple[int, ...]
    control: int


def read_handoff(env: cabc.Mapping[str, str]) -> LeaseHandoff | None:
    """Parse and inspect an offer without changing flags or the environment.

    For example, ``read_handoff({})`` leaves legacy handling unchanged.
    Invalid offers fail before any compiler helpers run.

    Returns
    -------
    LeaseHandoff | None
        Validated lock and control rights, or no strict offer.

    Raises
    ------
    ValueError
        Malformed or mixed offer.
    OSError
        A descriptor could not be inspected.
    """  # ruff: ignore[extraneous-docstring-exception] - descriptor inspection propagates kernel OSError.
    if LEASES not in env and CONTROL not in env:
        return None
    if LEASE_FDS_VARIABLE in env:
        raise ValueError
    locks = parse_descriptor_offer(env.get(LEASES, ""))
    (control,) = parse_descriptor_offer(env.get(CONTROL, ""))
    inspect_descriptor_roles(locks, control)
    return LeaseHandoff(locks, control)


def mark_handoff_close_on_exec(handoff: LeaseHandoff) -> None:
    """Mark every accepted hold-only descriptor close-on-exec.

    Raises
    ------
    OSError
        A descriptor could not be marked close-on-exec.
    """  # ruff: ignore[extraneous-docstring-exception] - fcntl can fail for a stale descriptor.
    for fd in (*handoff.locks, handoff.control):
        flags = fcntl.fcntl(fd, fcntl.F_GETFD)
        fcntl.fcntl(fd, fcntl.F_SETFD, flags | fcntl.FD_CLOEXEC)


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
