"""Sample purpose-shaped status inputs with explicit host probes.

The supervisor composition edge supplies ledger values and its descriptor
budget. The sampler reads only the two supplied process probes. For example
tests can report a fixed limit and descriptor list without reading procfs.
The resulting snapshot contains no live handles.
"""

import dataclasses as dc
import resource
import typing as typ

from buildlimits import descriptors
from buildlimits.status_snapshot import Diagnostics, Snapshot

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits import descriptor_budget, recovery_outlook, status_snapshot


@dc.dataclass(frozen=True, slots=True)
class DescriptorProbes:
    """Process queries injected together, e.g. fixed limits and an empty fd list."""

    limits: cabc.Callable[[], tuple[int, int]]
    opened: cabc.Callable[[], cabc.Collection[int]]


def _limits() -> tuple[int, int]:
    """Read the process limits, e.g. soft 1024 and hard 4096.

    Returns
    -------
    tuple[int, int]
        Soft and hard descriptor limits.
    """
    return resource.getrlimit(resource.RLIMIT_NOFILE)


def _opened() -> cabc.Collection[int]:
    """Read process descriptors, e.g. the three standard streams.

    Returns
    -------
    cabc.Collection[int]
        Descriptors open during enumeration.
    """
    return descriptors.open_descriptors_except(())


system_probes = DescriptorProbes(_limits, _opened)


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class Inputs:
    """Captured ledger values and the request descriptor budget for one sample."""

    pool: status_snapshot.Pool
    cache: status_snapshot.Cache
    recovery: recovery_outlook.RecoverySnapshot
    lifecycle: status_snapshot.Lifecycle
    queued: tuple[status_snapshot.Waiting, ...]
    groups: tuple[status_snapshot.Compiler, ...]
    descriptor_budget: descriptor_budget.DescriptorBudget
    retained: int
    outcomes: dict[str, object] | None
    retention: dict[str, object] | None


@dc.dataclass(frozen=True, slots=True)
class Source:
    """A status-only reader, e.g. read(10.0) captures one monotonic turn."""

    read: cabc.Callable[[float], Inputs]


def sample(inputs: Inputs, *, probes: DescriptorProbes) -> Snapshot:
    """Sample diagnostics, e.g. supplied empty descriptors report zero open.

    Returns
    -------
    Snapshot
        Detached observations for explicit readiness classification and projection.
    """
    soft, hard = probes.limits()
    try:
        count = len(probes.opened())
    except OSError as error:
        count, sampling_errno = None, error.errno
    else:
        sampling_errno = None
    gauges = inputs.descriptor_budget.describe(
        inputs.retained,
        sample={
            "soft": soft,
            "hard": hard,
            "open": count,
            "soft_limit": soft,
            "hard_limit": hard,
            "sampling_errno": sampling_errno,
        },
    )
    return Snapshot(
        pool=inputs.pool,
        cache=inputs.cache,
        recovery=inputs.recovery,
        lifecycle=inputs.lifecycle,
        queued=inputs.queued,
        groups=inputs.groups,
        diagnostics=Diagnostics(
            descriptors=gauges, outcomes=inputs.outcomes, retention=inputs.retention
        ),
    )
