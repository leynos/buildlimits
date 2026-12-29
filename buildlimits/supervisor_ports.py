"""Bind host control and cache adapters at supervisor composition.

Supervisor accepts these optional ports without consulting global factories in
embedded callers. The cache observer factory remains owned by cache_backends.
"""

import dataclasses as dc
import typing as typ

from buildlimits import cache_backends

if typ.TYPE_CHECKING:
    from buildlimits import config
    from buildlimits.systemd import UserManager


@dc.dataclass(frozen=True, slots=True)
class SupervisorPorts:
    """Host control and selected cache adapters supplied at composition.

    Defaults construct the user manager and select cache adapters from settings.
    """

    manager: UserManager | None = None
    backends: cache_backends.Backends | None = None

    def select_backends(
        self, settings: config.SupervisorConfig, manager: UserManager
    ) -> cache_backends.Backends:
        """Use injected cache adapters or compose the configured defaults.

        Returns
        -------
        Backends
            The selected composition, control and observation capabilities.
        """
        return (
            self.backends
            if self.backends is not None
            else cache_backends.select(settings, manager)
        )
