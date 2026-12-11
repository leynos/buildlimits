"""Admission-priority settings: whether gating compiles may jump the queue.

The switch and its bound live with the supervisor configuration, but their rules
are about queue order rather than the cache, so they sit here beside
``config_retention``. ADR 017 explains why the bound is a bypass count and why
the switch ships off.
"""

import typing as typ

from buildlimits.admission_selection import Priority

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ADMISSION_PRIORITIES = ("off", "gating")
DEFAULT_MAX_BYPASS = 4
MAX_BYPASS = 1000

type Rule = tuple[cabc.Callable[[typ.Any], bool], str]


class PrioritySettings(typ.Protocol):
    """The configuration fields the priority rules read."""

    @property
    def admission_priority(self) -> str:
        """``off`` for first-in, first-out, or ``gating`` to prefer gating."""

    @property
    def priority_max_bypass(self) -> int:
        """How many times a request may be overtaken before it is protected."""


def effective_max_bypass(settings: PrioritySettings) -> int:
    """Return the bypass bound admission should use; zero means first-in, first-out.

    Parameters
    ----------
    settings : PrioritySettings
        The validated configuration.

    Returns
    -------
    int
        Zero while the switch is off, otherwise ``priority_max_bypass``.

    Examples
    --------
    >>> from types import SimpleNamespace as NS
    >>> effective_max_bypass(NS(admission_priority="off", priority_max_bypass=4))
    0
    >>> effective_max_bypass(NS(admission_priority="gating", priority_max_bypass=4))
    4
    """
    return (
        settings.priority_max_bypass if settings.admission_priority == "gating" else 0
    )


def priority_for(settings: PrioritySettings) -> Priority:
    """Build the queue-order policy admission starts with.

    Returns
    -------
    Priority
        An empty policy carrying the effective bound.
    """
    return Priority(max_bypass=effective_max_bypass(settings))


def priority_rules() -> tuple[Rule, ...]:
    """Return the range rules for the priority settings.

    Returns
    -------
    tuple[Rule, ...]
        Each rule's predicate and the message reported when it fails.
    """
    return (
        (
            lambda config: config.admission_priority in ADMISSION_PRIORITIES,
            f"admission_priority must be one of {', '.join(ADMISSION_PRIORITIES)}",
        ),
        (
            lambda config: 1 <= config.priority_max_bypass <= MAX_BYPASS,
            f"priority_max_bypass must be between 1 and {MAX_BYPASS}",
        ),
    )
