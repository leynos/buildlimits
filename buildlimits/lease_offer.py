"""Parse and validate the descriptors in an RFC 0004 lease offer.

This boundary rejects malformed text and unsupported descriptor roles before
the custody adapter changes inheritance flags or sends the scope for arming.
"""

import os
import socket
import stat
import typing as typ

from buildlimits.lease_fds import LEASE_FDS_VARIABLE
from buildlimits.lease_handoff import LeaseHandoff

if typ.TYPE_CHECKING:
    import collections.abc as cabc

from buildlimits.lease_fds import FIRST_LEASE_DESCRIPTOR, LAST_DESCRIPTOR

LEASES = "BUILD_RESOURCE_LEASE_FDS"
CONTROL = "BUILD_RESOURCE_LEASE_CONTROL"
MAX_LOCKS = 16
MAX_DIGITS = len(str(LAST_DESCRIPTOR))


def parse_descriptor_offer(value: str) -> tuple[int, ...]:
    """Parse a bounded canonical offer such as ``v1:7,9`` into descriptors.

    Returns
    -------
    tuple[int, ...]
        Offered descriptors.

    Raises
    ------
    ValueError
        Invalid offer syntax or bounds.
    """  # ruff: ignore[extraneous-docstring-exception] - validation is delegated.
    return tuple(_descriptor_number(text) for text in _offer_entries(value))


def _offer_entries(value: str) -> list[str]:
    """Return bounded, digit-limited entries from a versioned descriptor offer.

    Returns
    -------
    list[str]
        Descriptor text entries in their offered order.

    Raises
    ------
    ValueError
        Invalid version, count or entry length.
    """
    if not value.startswith("v1:") or len(value) > 3 + MAX_LOCKS * 11:
        raise ValueError
    entries = value[3:].split(",")
    if len(entries) > MAX_LOCKS or any(len(text) > MAX_DIGITS for text in entries):
        raise ValueError
    return entries


def _descriptor_number(text: str) -> int:
    """Parse one canonical descriptor number within the lease range.

    Returns
    -------
    int
        The offered descriptor.

    Raises
    ------
    ValueError
        Invalid decimal syntax or descriptor range.
    """
    number = int(text)
    if not FIRST_LEASE_DESCRIPTOR <= number <= LAST_DESCRIPTOR or str(number) != text:
        raise ValueError
    return number


def inspect_descriptor_roles(locks: tuple[int, ...], control: int) -> None:
    """Inspect for distinct lock files and a connected control socket.

    This function performs read-only kernel queries and closes its temporary
    duplicate of the control descriptor before returning.

    Raises
    ------
    ValueError
        Unsupported or aliased descriptor roles.
    OSError
        A descriptor could not be inspected or the control peer was unavailable.
    """  # ruff: ignore[extraneous-docstring-exception] - descriptor inspection propagates kernel OSError.
    _validate_lock_descriptors(locks)
    _validate_control_socket(control)


def _validate_lock_descriptors(locks: tuple[int, ...]) -> None:
    """Require every lease right to name a distinct regular file.

    Raises
    ------
    ValueError
        A descriptor is not a regular file or aliases another lease right.
    OSError
        A descriptor could not be inspected.
    """  # ruff: ignore[extraneous-docstring-exception] - fstat propagates kernel OSError.
    identities = {_lock_identity(fd) for fd in locks}
    if len(identities) != len(locks):
        raise ValueError


def _lock_identity(fd: int) -> tuple[int, int]:
    """Identify a regular lock file so duplicated descriptors compare equal.

    Returns
    -------
    tuple[int, int]
        Device and inode, shared by hard links to the same lock.

    Raises
    ------
    ValueError
        The offered descriptor is not a regular file.
    """
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError
    return info.st_dev, info.st_ino


def _validate_control_socket(control: int) -> None:
    """Require a connected Unix sequenced-packet control socket.

    Raises
    ------
    ValueError
        The descriptor is not a connected Unix sequenced-packet socket.
    OSError
        The descriptor could not be inspected or its peer was unavailable.
    """  # ruff: ignore[extraneous-docstring-exception] - fstat, dup and peer lookup propagate OSError.
    if not stat.S_ISSOCK(os.fstat(control).st_mode):
        raise ValueError
    with socket.socket(fileno=os.dup(control)) as channel:
        if channel.family != socket.AF_UNIX or channel.type != socket.SOCK_SEQPACKET:
            raise ValueError
        channel.getpeername()


def read_handoff(
    env: cabc.Mapping[str, str],
    *,
    inspector: cabc.Callable[[tuple[int, ...], int], None] = inspect_descriptor_roles,
) -> LeaseHandoff | None:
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
    if env.keys().isdisjoint((LEASES, CONTROL)):
        return None
    if LEASE_FDS_VARIABLE in env:
        raise ValueError
    locks = parse_descriptor_offer(env.get(LEASES, ""))
    (control,) = parse_descriptor_offer(env.get(CONTROL, ""))
    inspector(locks, control)
    return LeaseHandoff(locks, control)
