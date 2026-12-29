"""Observe an overlap through the drain command's injected clock and observer.

The fixture calls the real drain command through ports composed by ServerWatch.
Only settlement time is frozen; gate and health operations retain real time.
The ordinary service entry point owns startup and cleanup throughout the probe.

The class-method patch is the fixture's composition seam because service.main
owns its ServerWatch construction. It is confined to this supervisor subprocess
and substitutes only port composition. The real release_drained_tokens command
and ordinary service lifecycle still run. Dedicated OwnerPoll writes the marker
only for the observed call; it never replaces a decision or release policy.
"""

import dataclasses as dc
import sys
import typing as typ
from pathlib import Path
from unittest import mock

from buildlimits import server_drain, server_release, service
from buildlimits.server_watch import ServerWatch

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.cache_backend import DrainObservation
    from buildlimits.drain_ports import DrainObserverPort, DrainProbePort
    from buildlimits.effects import Effect


@dc.dataclass(slots=True)
class OwnerProbe:
    """Capture the exact root count returned through the real probe port."""

    original: DrainProbePort
    one_root: bool = False

    def drain_observation(self) -> DrainObservation:
        """Read once and preserve the backend observation unchanged.

        Returns
        -------
        DrainObservation
            The exact sample consumed by the production drain command.
        """
        reading = self.original.drain_observation()
        self.one_root = reading.active_compiles == 1
        return reading


@dc.dataclass(slots=True)
class OwnerPoll:
    """Observe production decisions after the waiting client enters admission."""

    original: DrainObserverPort
    waiting: Path
    observed: Path
    covered: cabc.Callable[[], bool]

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
        if self.covered():
            self.observed.touch()
        return result


def observe(waiting: str, observed: str, config: str) -> None:
    """Inject frozen drain time while preserving the service lifecycle."""
    frozen: float | None = None

    def observed_drain(watch: ServerWatch) -> list[Effect]:
        """Drive the real command through fixture-specific ports.

        Returns
        -------
        list[Effect]
            The unchanged effects from the production drain command.
        """
        nonlocal frozen
        ports = watch.drain_command_ports()
        if frozen is None:
            frozen = ports.settlement_clock()
        probe = OwnerProbe(ports.probe)
        observer = OwnerPoll(
            ports.observer,
            Path(waiting),
            Path(observed),
            lambda: (
                probe.one_root
                and server_release.owner_count(ports.ledger.groups.values()) == 1
            ),
        )
        command = dc.replace(
            ports, probe=probe, observer=observer, settlement_clock=lambda: frozen
        )
        return server_drain.release_drained_tokens(watch.drain, command)

    with mock.patch.object(ServerWatch, "release_drained_tokens", observed_drain):
        sys.exit(service.main(["--config", config]))
