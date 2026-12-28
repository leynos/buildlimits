"""Caller process attributes that a supervisor-forked compiler must inherit.

The supervisor forks each compiler. Capture the caller's umask, niceness and
resource limits and convert host values to portable values. The launch code
applies the plan before exec. Re-export the API of buildlimits.attribute_policy,
which owns planning and refusal. Omitted limits retain the supervisor values.
"""

import os
import resource
from pathlib import Path

from buildlimits.attribute_policy import (
    INFINITY,
    AttributePlan,
    AttributeRefusalError,
    CompileContext,
    ProcessAttributes,
    at_most,
    plan_attributes,
    plan_limit,
)

# Preserve the original import surface for callers of the combined module.
__all__ = [
    "INFINITY",
    "RLIMIT_NAMES",
    "AttributeCaptureError",
    "AttributePlan",
    "AttributeRefusalError",
    "ProcessAttributes",
    "at_most",
    "capture",
    "current_limits",
    "current_umask",
    "plan_attributes",
    "plan_limit",
]

RLIMIT_NAMES: tuple[str, ...] = tuple(
    name
    for name in (
        "RLIMIT_AS",
        "RLIMIT_CORE",
        "RLIMIT_CPU",
        "RLIMIT_DATA",
        "RLIMIT_FSIZE",
        "RLIMIT_LOCKS",
        "RLIMIT_MEMLOCK",
        "RLIMIT_MSGQUEUE",
        "RLIMIT_NICE",
        "RLIMIT_NOFILE",
        "RLIMIT_NPROC",
        "RLIMIT_RSS",
        "RLIMIT_RTPRIO",
        "RLIMIT_RTTIME",
        "RLIMIT_SIGPENDING",
        "RLIMIT_STACK",
    )
    if hasattr(resource, name)
)


class AttributeCaptureError(Exception):
    """The process's attributes cannot be read without changing them."""


def capture() -> ProcessAttributes:
    """Capture this process's umask, niceness and resource limits.

    Returns
    -------
    ProcessAttributes
        The current attributes, in portable form.
    """
    return ProcessAttributes(
        umask=current_umask(),
        nice=os.getpriority(os.PRIO_PROCESS, 0),
        rlimits=current_limits(),
    )


def sample_compile_context() -> CompileContext:
    """Sample supervisor niceness and supported limits for one admission.

    A failed host query propagates ``OSError`` to the admission boundary.

    Returns
    -------
    CompileContext
        The process observations used to plan a compiler request.
    """
    current_limits_sample = current_limits()
    current_nice = os.getpriority(os.PRIO_PROCESS, 0)
    return CompileContext(current_nice, current_limits_sample)


def current_umask() -> int:
    """Read the umask without changing it.

    ``os.umask`` can only read by setting, which would race with other
    threads, so the value comes only from ``/proc/self/status``. A kernel
    that does not report it there fails the capture rather than guessing.

    Returns
    -------
    int
        The file-creation mask.

    Raises
    ------
    AttributeCaptureError
        If ``/proc/self/status`` has no valid ``Umask`` field.
    """
    for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
        if line.startswith("Umask:"):
            field = line.split(":", 1)[1].strip()
            try:
                return int(field, 8)
            except ValueError as error:
                msg = f"cannot read the umask from {field!r}"
                raise AttributeCaptureError(msg) from error
    msg = "cannot read the umask: /proc/self/status has no Umask field"
    raise AttributeCaptureError(msg)


def current_limits() -> dict[str, tuple[int, int]]:
    """Read every known resource limit, in portable form.

    Returns
    -------
    dict[str, tuple[int, int]]
        ``(soft, hard)`` per resource name.
    """
    return {
        name: _to_portable(resource.getrlimit(getattr(resource, name)))
        for name in RLIMIT_NAMES
    }


def _to_portable(pair: tuple[int, int]) -> tuple[int, int]:
    """Represent ``RLIM_INFINITY`` as ``-1``.

    Returns
    -------
    tuple[int, int]
        The pair in portable form.
    """
    soft, hard = pair
    return _value_to_portable(soft), _value_to_portable(hard)


def _value_to_portable(value: int) -> int:
    """Map one limit to portable form.

    Returns
    -------
    int
        ``-1`` for infinity, otherwise the value.
    """
    return INFINITY if value == resource.RLIM_INFINITY else value
