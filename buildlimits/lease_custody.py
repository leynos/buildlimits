"""Bind a producer's existing locks to one compiler scope (RFC 0004).

The independent producer custodian owns the locks throughout. Only its private
control socket crosses the admission connection, outside compiler targets.
"""

import fcntl
import os
import socket
import stat
import typing as typ

from buildlimits.lease_fds import LEASE_FDS_VARIABLE
from buildlimits.lease_offer import (
    CONTROL,
    LEASES,
    parse_descriptor_offer,
    validate_descriptor_roles,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

ACK_SECONDS = 5.0


def take_control(env: cabc.MutableMapping[str, str]) -> int | None:
    """Consume a validated producer offer or return None for ordinary launches.

    For example, `take_control({})` leaves legacy handling unchanged. Invalid
    offers fail before any compiler helpers run.

    Returns
    -------
    int | None
        Private socket descriptor for strict requests.

    Raises
    ------
    ValueError
        Malformed or mixed offer.
    """
    if LEASES not in env and CONTROL not in env:
        return None
    if LEASE_FDS_VARIABLE in env:
        raise ValueError
    locks = parse_descriptor_offer(env.get(LEASES, ""))
    (control,) = parse_descriptor_offer(env.get(CONTROL, ""))
    validate_descriptor_roles(locks, control)
    for fd in (*locks, control):
        flags = fcntl.fcntl(fd, fcntl.F_GETFD)
        fcntl.fcntl(fd, fcntl.F_SETFD, flags | fcntl.FD_CLOEXEC)
    del env[LEASES], env[CONTROL]
    return control


def confirm_custody(scope: Path, control: int) -> str | None:
    """Return None only after the producer accepts the placed child's scope.

    For example, an unavailable scope yields a bounded launch refusal. Passing
    the open events file pins the observed identity across supervisor death.

    Returns
    -------
    str | None
        Bounded refusal reason or None on success.
    """
    try:
        if not stat.S_ISSOCK(os.fstat(control).st_mode):
            return "unsupported lease channel"
        with socket.socket(fileno=os.dup(control)) as channel:
            if (
                channel.family != socket.AF_UNIX
                or channel.type != socket.SOCK_SEQPACKET
            ):
                return "unsupported lease channel"
            channel.settimeout(ACK_SECONDS)
            if _arm_scope(channel, scope):
                return None
    except TimeoutError:
        return "lease custody timed out"
    except OSError:
        return "lease custodian unavailable"
    return "lease custody refused"


def _arm_scope(channel: socket.socket, scope: Path) -> bool:
    """Send the opened scope identity and report an exact arm acknowledgement.

    Returns
    -------
    bool
        Whether the producer returned the exact arm acknowledgement.
    """
    with (scope / "cgroup.events").open("rb") as events:
        socket.send_fds(channel, [b"arm"], [events.fileno()])
        return channel.recv(6) == b"armed"
