"""Implement Linux compiler-group control and scope observations.

This module implements the ``Running`` and ``Scopes`` records for the
``Population`` and scope-control contracts in :mod:`buildlimits.group_control`.
It owns cgroup observations and signalling. :mod:`buildlimits.groups` and the
supervisor's placement and recovery paths consume these records. Lifecycle
policy remains in :mod:`buildlimits.group_drain`, and this adapter never
returns an admission token.
"""

import dataclasses as dc
import functools as ft
import typing as typ

from buildlimits import cgroups
from buildlimits.group_control import Population

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits import launch
    from buildlimits.drain_metrics import DrainMetrics


@dc.dataclass(slots=True)
class Running:
    """The operating-system side of an admitted group.

    Attributes
    ----------
    group_id : str
        The admission group identifier.
    request_id : int
        The request it serves.
    scope_dir : Path
        The scope's control-group directory.
    child : launch.HeldChild
        The launch child, later the group's leader.
    kill_at : float | None
        When to escalate a termination to ``SIGKILL``.
    exec_error : str | None
        Bounded setup diagnostic retained when a held launch is abandoned.
    """

    group_id: str
    request_id: int
    scope_dir: Path
    child: launch.HeldChild
    kill_at: float | None = None
    exec_error: str | None = None


@dc.dataclass(frozen=True, slots=True)
class Scopes:
    """Borrow the registry and its current metrics for one control pass."""

    running: cabc.Mapping[str, Running]
    metrics: DrainMetrics

    def signal_scope(self, group_id: str, *, force: bool) -> None:
        """For example, force a due group through the escalation observer."""
        self.metrics.call(
            "escalate" if force else "terminate",
            ft.partial(
                cgroups.terminate, self.running[group_id].scope_dir, force=force
            ),
        )

    def population(self, group_id: str) -> Population:
        """Read the scope without changing metrics or lifecycle state.

        Read failures propagate for retry.

        Returns
        -------
        Population
            Whether the group is populated or verified empty.

        Notes
        -----
        Propagates OSError from control operations and KeyError for a missing
        registry entry. These originate in collaborators. The ScopeControl
        protocol documents their Raises contract.
        """
        populated = cgroups.is_populated(self.running[group_id].scope_dir)
        return Population.POPULATED if populated else Population.EMPTY


class ObservedScopes(Scopes):
    """Apply drain metrics at the adapter boundary for a control pass.

    For example, a populated reading records pending work and is returned
    unchanged. Direct Scopes queries remain available without observation.
    """

    def observe_population(self, group_id: str) -> Population:
        """Record one query, preserving its result and original exception.

        Returns
        -------
        Population
            The underlying scope reading, unchanged by metric delivery.
        """
        read_population = super().population
        return self.metrics.call(
            "empty_check",
            lambda: read_population(group_id),
            pending=lambda result: result is Population.POPULATED,
        )
