"""Plan reachable compiler attributes from portable caller and child values.

Use ProcessAttributes and synthetic observations to test planning without
accessing the operating system, /proc or the resource module. Compare limits
with at_most and INFINITY. Use plan_limit for one resource and plan_attributes
to produce an AttributePlan or raise AttributeRefusalError.

The attributes module samples the host and re-exports this API.
The request_validation module plans from the supplied supervisor sample.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

INFINITY = -1
"""The portable form of ``resource.RLIM_INFINITY``."""


class AttributeRefusalError(Exception):
    """A caller attribute cannot be reproduced without privilege."""


@dc.dataclass(frozen=True, slots=True)
class AttributePlan:
    """The attributes the launch child will set.

    Attributes
    ----------
    umask : int
        The file-creation mask to set.
    nice : int
        The niceness to set.
    rlimits : dict[str, tuple[int, int]]
        The ``(soft, hard)`` limit to set per resource, in portable form.
    """

    umask: int
    nice: int
    rlimits: dict[str, tuple[int, int]]


@dc.dataclass(frozen=True, slots=True)
class ProcessAttributes:
    """Caller process attributes that a forked compiler would otherwise lose.

    Attributes
    ----------
    umask : int
        The caller's file-creation mask.
    nice : int
        The caller's scheduling niceness.
    rlimits : dict[str, tuple[int, int]]
        Resource limits by ``resource`` module name, as ``(soft, hard)``;
        ``resource.RLIM_INFINITY`` is carried as ``-1``.
    """

    umask: int
    nice: int
    rlimits: dict[str, tuple[int, int]]


def at_most(left: int, right: int) -> bool:
    """Compare two limits in portable form, where ``-1`` is infinity.

    Parameters
    ----------
    left : int
        A limit.
    right : int
        Another limit.

    Returns
    -------
    bool
        Whether ``left`` does not exceed ``right``.

    Examples
    --------
    >>> at_most(5, INFINITY), at_most(INFINITY, 5), at_most(INFINITY, INFINITY)
    (True, False, True)
    """
    if right == INFINITY:
        return True
    if left == INFINITY:
        return False
    return left <= right


def plan_limit(caller: tuple[int, int], current: tuple[int, int]) -> tuple[int, int]:
    """Plan one resource limit for the compiler.

    The caller's hard limit is kept when the supervisor can reach it, and
    otherwise capped at the supervisor's; the caller's soft limit is always
    kept.

    Parameters
    ----------
    caller : tuple[int, int]
        The caller's ``(soft, hard)`` limit, in portable form.
    current : tuple[int, int]
        The launch child's current ``(soft, hard)`` limit, in portable form.

    Returns
    -------
    tuple[int, int]
        The ``(soft, hard)`` limit to set.

    Raises
    ------
    AttributeRefusalError
        If the caller's soft limit exceeds what the launch child can set.

    Examples
    --------
    >>> plan_limit((1024, 4096), (1024, INFINITY))
    (1024, 4096)
    >>> plan_limit((1024, INFINITY), (1024, 4096))
    (1024, 4096)
    """
    caller_soft, caller_hard = caller
    current_hard = current[1]
    hard = caller_hard if at_most(caller_hard, current_hard) else current_hard
    if not at_most(caller_soft, hard):
        msg = f"soft limit {caller_soft} exceeds the reachable hard limit {hard}"
        raise AttributeRefusalError(msg)
    return caller_soft, hard


def plan_attributes(
    caller: ProcessAttributes,
    current_nice: int,
    current_limits: cabc.Mapping[str, tuple[int, int]],
) -> AttributePlan:
    """Plan every attribute the launch child sets.

    Parameters
    ----------
    caller : ProcessAttributes
        The attributes the adapter captured.
    current_nice : int
        The launch child's current niceness.
    current_limits : Mapping[str, tuple[int, int]]
        The launch child's current limits, in portable form.

    Returns
    -------
    AttributePlan
        The attributes to set.

    Raises
    ------
    AttributeRefusalError
        If the caller's priority is higher than the launch child's, a soft
        limit is out of reach, or a limit names an unknown resource.
    """
    if caller.nice < current_nice:
        msg = f"cannot raise priority from niceness {current_nice} to {caller.nice}"
        raise AttributeRefusalError(msg)
    limits: dict[str, tuple[int, int]] = {}
    for name, pair in caller.rlimits.items():
        if name not in current_limits:
            msg = f"unknown resource limit {name!r}"
            raise AttributeRefusalError(msg)
        limits[name] = plan_limit(pair, current_limits[name])
    return AttributePlan(umask=caller.umask & 0o777, nice=caller.nice, rlimits=limits)
