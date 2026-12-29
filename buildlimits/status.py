"""The status document that the supervisor reports about itself.

Guildmaster reports no free, held or waiting counts, and probing its pool by
reading it would take a token. The status therefore comes from the
supervisor's own state: capacity, held tokens, waiting requests, running and
draining groups, and whether new groups are being cached. :func:`describe`
captures typed observations at the supervisor composition edge through
:func:`collect`, which calls the narrow :func:`sample` adapter,
then calls :func:`buildlimits.status_snapshot.project`. The resulting
:class:`~buildlimits.status_snapshot.Snapshot` contains
:class:`~buildlimits.admission_state.Counts`,
:class:`~buildlimits.recovery_outlook.RecoverySnapshot` and the queue,
compiler, cache and lifecycle values defined in
:mod:`buildlimits.status_snapshot`. Projection allocates fresh mutable
containers without changing those observations. :mod:`buildlimits.status_client`
fetches it, :mod:`buildlimits.status_render` presents it, and
:mod:`buildlimits.status_cli` is the operator command.
"""

import typing as typ

from buildlimits import status_readiness, supervisor_status
from buildlimits.status_sampling import DescriptorProbes, Source, system_probes
from buildlimits.status_sampling import sample as sample
from buildlimits.status_snapshot import Snapshot, project

if typ.TYPE_CHECKING:
    from buildlimits.supervisor import Supervisor


def describe(supervisor: Supervisor) -> dict[str, object]:
    """Describe a supervisor's current state.

    Parameters
    ----------
    supervisor : Supervisor
        The running supervisor.

    Returns
    -------
    dict[str, object]
        A JSON-compatible document with queue budgets and live descriptor gauges.
        Failed enumeration reports an unknown count and its errno; unlimited
        limits use ``-1``. Compatibility limit aliases share the same sample.
        The ``admission`` object separates readiness from ``healthy``: it reports
        ``state``, ``ready``, a count-only ``reason``, and the ``running``,
        ``draining``, ``server_drain`` and ``queued`` counts. Its six states are
        ``ready``, ``saturated``, ``draining``, ``blocked``, ``closing`` and
        ``unhealthy``; only the first three set ``ready`` to true. The queued
        count comes from the admission queue, and cache reachability does not
        affect this classification. The function only reads this ledger; it
        does not release tokens. When outcome recording is on, a top-level
        ``retention`` section reports the effective limits and the active
        file's retained row count, bytes and observation span. Closed-history
        counts belong to the archive command's report, which owns that state.
    """
    snapshot = collect(supervisor_status.bind(supervisor), supervisor.clock())
    return project(snapshot, readiness=status_readiness.classify(snapshot))


def collect(
    source: Source, now: float, *, probes: DescriptorProbes = system_probes
) -> Snapshot:
    """Read the status source once, e.g. collect(source, 10.0) fixes elapsed time.

    Returns
    -------
    Snapshot
        Captured observations without live handles or derived readiness.
    """
    return sample(source.read(now), probes=probes)
