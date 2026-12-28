"""Plan reachable compiler attributes from portable caller and child values.

Use ProcessAttributes and synthetic observations to test planning without
accessing the operating system, /proc or the resource module. Compare limits
with at_most and INFINITY. Use plan_limit for one resource and plan_attributes
to produce an AttributePlan or raise AttributeRefusalError. Use
omitted_limit_names and omitted_limit_warning to describe partial captures
without performing journal I/O.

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


@dc.dataclass(frozen=True, slots=True)
class CompileContext:
    """Supervisor observations used to plan one compiler request.

    Attributes
    ----------
    current_nice : int
        Supervisor niceness sampled for this admission.
    current_limits : Mapping[str, tuple[int, int]]
        Portable resource limits sampled for this admission, including
        RLIMIT_NOFILE for descriptor-target validation.
    """

    current_nice: int
    current_limits: cabc.Mapping[str, tuple[int, int]]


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


def omitted_limit_names(
    supplied_names: cabc.Iterable[str], sampled_names: cabc.Iterable[str]
) -> tuple[str, ...]:
    """Return sorted sampled limit names absent from the caller's request.

    Parameters
    ----------
    supplied_names : Iterable[str]
        Resource names carried by the caller's request.
    sampled_names : Iterable[str]
        Resource names present in the supervisor's process sample.

    Returns
    -------
    tuple[str, ...]
        Sampled names the request omitted, sorted for stable diagnostics.

    Examples
    --------
    >>> omitted_limit_names(
    ...     ["RLIMIT_NOFILE"], ["RLIMIT_STACK", "RLIMIT_NOFILE", "RLIMIT_CORE"]
    ... )
    ('RLIMIT_CORE', 'RLIMIT_STACK')
    """
    return tuple(sorted(set(sampled_names) - set(supplied_names)))


def omitted_limit_warning(omitted_names: cabc.Iterable[str]) -> str:
    """Describe partial capture and its conditional inheritance behaviour.

    Parameters
    ----------
    omitted_names : Iterable[str]
        Resource names that the request did not supply.

    Returns
    -------
    str
        Bounded diagnostic text with names in stable order.

    Examples
    --------
    >>> "RLIMIT_CORE, RLIMIT_STACK" in omitted_limit_warning(
    ...     ["RLIMIT_STACK", "RLIMIT_CORE"]
    ... )
    True
    """
    names = tuple(sorted(omitted_names))
    return (
        f"caller attributes incomplete: {len(names)} resource limit(s): "
        f"{', '.join(names)}; omitted limits will inherit supervisor values "
        "if admission succeeds"
    )
