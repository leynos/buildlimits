"""Observe an overlap through the drain command's injected clock and observer.

The fixture calls the real ServerWatch command with a frozen clock on a clone
that shares its ledger and drain state. Other watch operations retain real time.
The ordinary service entry point owns startup and cleanup throughout the probe.
"""

import dataclasses as dc
import sys
import typing as typ
from pathlib import Path
from unittest import mock

from buildlimits import server_drain, service
from buildlimits.server_watch import ServerWatch

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.drain_ports import DrainObserverPort
    from buildlimits.effects import Effect


@dc.dataclass(slots=True)
class OwnerPoll:
    """Observe production decisions after the waiting client enters admission."""

    original: DrainObserverPort
    waiting: Path
    observed: Path

    def call[T](
        self,
        operation: str,
        action: cabc.Callable[[], T],
        *,
        pending: cabc.Callable[[T], bool] | None = None,
    ) -> T:
        """Return the real operation result and mark the required overlap.

        Returns
        -------
        T
            The unchanged result from the production observer.
        """
        armed = self.waiting.exists()
        result = self.original.call(operation, action, pending=pending)
        if not armed:
            return result
        if isinstance(result, server_drain.DrainDecision) and (
            result.owners,
            result.reading.active_compiles,
        ) == (1, 1):
            self.observed.touch()
        return result


def observe(waiting: str, observed: str, config: str) -> None:
    """Inject frozen drain time while preserving the service lifecycle."""
    original = ServerWatch.release_drained_tokens
    frozen: float | None = None

    def observed_drain(watch: ServerWatch) -> list[Effect]:
        """Drive the real command through fixture-specific ports.

        Returns
        -------
        list[Effect]
            The unchanged effects from the production drain command.
        """
        nonlocal frozen
        if frozen is None:
            frozen = watch.clock()
        command = dc.replace(
            watch,
            settlement_clock=lambda: frozen,
            drain_metrics=OwnerPoll(watch.drain_metrics, Path(waiting), Path(observed)),
        )
        return original(command)

    with mock.patch.object(ServerWatch, "release_drained_tokens", observed_drain):
        sys.exit(service.main(["--config", config]))
