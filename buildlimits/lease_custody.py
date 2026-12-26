"""Bind a producer's existing locks to one compiler scope (RFC 0004).

The independent producer custodian owns the locks throughout. Only its private
control socket crosses the admission connection, outside compiler targets.
"""

import fcntl
import os
import socket
import stat
import typing as typ

from buildlimits.lease_fds import (
    FIRST_LEASE_DESCRIPTOR,
    LAST_DESCRIPTOR,
    LEASE_FDS_VARIABLE,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

LEASES = "BUILD_RESOURCE_LEASE_FDS"
CONTROL = "BUILD_RESOURCE_LEASE_CONTROL"
MAX_LOCKS = 16
MAX_DIGITS = len(str(LAST_DESCRIPTOR))
ACK_SECONDS = 5.0


def _numbers(value: str) -> tuple[int, ...]:
    """Parse a bounded canonical offer such as `v1:7,9` into (7, 9).

    Returns
    -------
    tuple[int, ...]
        Offered descriptors.

    Raises
    ------
    ValueError
        Invalid offer syntax or bounds.
    """
    if not value.startswith("v1:") or len(value) > 3 + MAX_LOCKS * 11:
        raise ValueError
    entries = value[3:].split(",")
    if len(entries) > MAX_LOCKS or any(len(text) > MAX_DIGITS for text in entries):
        raise ValueError
    numbers = tuple(map(int, entries))
    for text, number in zip(entries, numbers, strict=True):
        if (
            not FIRST_LEASE_DESCRIPTOR <= number <= LAST_DESCRIPTOR
            or str(number) != text
        ):
            raise ValueError
    return numbers


def _validate(locks: tuple[int, ...], control: int) -> None:
    """Reject stale or aliased offers before changing any descriptor flags.

    Raises
    ------
    ValueError
        Unsupported descriptor roles.
    """
    identities = set()
    for fd in locks:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError
        identities.add((info.st_dev, info.st_ino))
    if len(identities) != len(locks) or not stat.S_ISSOCK(os.fstat(control).st_mode):
        raise ValueError
    with socket.socket(fileno=os.dup(control)) as channel:
        if channel.family != socket.AF_UNIX or channel.type != socket.SOCK_SEQPACKET:
            raise ValueError
        channel.getpeername()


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
    locks = _numbers(env.get(LEASES, ""))
    (control,) = _numbers(env.get(CONTROL, ""))
    _validate(locks, control)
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
            with (scope / "cgroup.events").open("rb") as events:
                socket.send_fds(channel, [b"arm"], [events.fileno()])
                if channel.recv(6) == b"armed":
                    return None
    except TimeoutError:
        return "lease custody timed out"
    except OSError:
        return "lease custodian unavailable"
    return "lease custody refused"
