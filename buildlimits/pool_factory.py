"""Compose the selected token pool at the supervisor's restart barrier.

The service passes this factory to the supervisor. Construction is deferred
until previous cache work is accounted for, so no grant can arrive early.
"""

import typing as typ

from buildlimits.local_pool import LocalPool
from buildlimits.pool import TokenPool

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.config import SupervisorConfig
    from buildlimits.pool_port import PoolPort

    type Factory = cabc.Callable[[SupervisorConfig], PoolPort]


def open_pool(settings: SupervisorConfig) -> PoolPort:
    """Open the pool selected by validated settings.

    Parameters
    ----------
    settings : SupervisorConfig
        The local capacity or shared Guildmaster device for this supervisor.

    Returns
    -------
    PoolPort
        A fresh pool owned by the caller.

    Examples
    --------
    ``open_pool(SupervisorConfig())`` opens a local pool. Close it after use.
    """
    if settings.pool_backend == "local":
        return LocalPool(settings.slots)
    return TokenPool(settings.device)
