"""Bind a producer's existing locks to one compiler scope (RFC 0004).

The independent producer custodian owns the locks throughout. Only its private
control socket crosses the admission connection, outside compiler targets.
"""

import dataclasses as dc
import enum
import fcntl
import os
import socket
import stat
import typing as typ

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


@dc.dataclass(frozen=True, slots=True)
class LeaseHandoff:
    """Validated hold-only rights, before inheritance flags are changed."""

    locks: tuple[int, ...]
    control: int


def parse_handoff(env: cabc.Mapping[str, str]) -> LeaseHandoff | None:
    """Parse and inspect an offer without changing flags or the environment.

    For example, ``parse_handoff({})`` leaves legacy handling unchanged.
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


def arm_custody(
    scope: Path, control: int, *, ack_seconds: float = 5.0
) -> CustodyRefusal | None:
    """Ask the producer to fence the placed scope before its child is released.

    For example, a missing exact ``armed`` acknowledgement returns a bounded
    refusal and leaves the caller responsible for abandoning the held child.

    Returns
    -------
    CustodyRefusal | None
        A bounded refusal reason, or ``None`` after an exact arm acknowledgement.

    Notes
    -----
    Socket and scope-file failures return ``UNAVAILABLE``. No operating-system
    error escapes this boundary.
    """
    try:
        if not stat.S_ISSOCK(os.fstat(control).st_mode):
            return CustodyRefusal.REFUSED
        with socket.socket(fileno=os.dup(control)) as channel:
            if (
                channel.family != socket.AF_UNIX
                or channel.type != socket.SOCK_SEQPACKET
            ):
                return CustodyRefusal.REFUSED
            channel.settimeout(ack_seconds)
            if _arm_scope(channel, scope):
                return None
    except TimeoutError:
        return CustodyRefusal.TIMED_OUT
    except OSError:
        return CustodyRefusal.UNAVAILABLE
    return CustodyRefusal.REFUSED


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


def _arm_scope(channel: socket.socket, scope: Path) -> bool:
    """Send the opened scope identity and report an exact arm acknowledgement.

    Returns
    -------
    bool
        Whether the producer returned the exact arm acknowledgement.

    Raises
    ------
    OSError
        The scope handle could not be opened or the control exchange failed.
    """  # ruff: ignore[extraneous-docstring-exception] - scope-file and socket operations propagate OSError.
    with (scope / "cgroup.events").open("rb") as events:
        socket.send_fds(channel, [b"arm"], [events.fileno()])
        return channel.recv(6) == b"armed"
