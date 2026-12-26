"""Signal an actual drain reading during the second client's jobserver wait."""

import sys
import typing as typ
from pathlib import Path
from unittest import mock

from buildlimits import server_drain, service

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission import Group
    from buildlimits.cache_backend import DrainObservation
    from buildlimits.server_release import SettleStarts


def observe(waiting: str, observed: str, config: str) -> None:
    """Wrap the fixture's drain command without changing its decision."""
    original = server_drain.drain_decision

    def observed_read(
        read: cabc.Callable[[], DrainObservation],
        groups: cabc.Sequence[Group],
        *,
        since: SettleStarts,
        now: float,
    ) -> server_drain.DrainDecision:
        """Mark the vulnerable one-owner reading only after the client waits.

        Returns
        -------
        DrainDecision
            The unchanged production decision.
        """
        armed = Path(waiting).exists()
        decision = original(read, groups, since=since, now=now)
        covered = decision.owners == 1 and decision.reading.active_compiles == 1
        if armed and covered:
            Path(observed).touch()
        return decision

    with mock.patch.object(server_drain, "drain_decision", observed_read):
        sys.exit(service.main(["--config", config]))
