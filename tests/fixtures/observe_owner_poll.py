"""Signal an actual drain reading during the second client's jobserver wait.

For issue #104, tests/test_cache_recovery_systemd.py launches this subprocess
probe as its isolated supervisor. It wraps buildlimits.server_drain's
drain_decision, freezing only the settlement instant so a slow test cannot
exhaust the five-second wait. The wrapper touches the observed marker only
when the waiting marker exists and the reading sees one owner and one active
compile. It returns the production decision unchanged. The probe runs
buildlimits.service.main with the supplied configuration and exits with its
result.
"""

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
    frozen: float | None = None

    def observed_read(
        read: cabc.Callable[[], DrainObservation],
        groups: cabc.Sequence[Group],
        *,
        since: SettleStarts,
        clock: cabc.Callable[[], float],
    ) -> server_drain.DrainDecision:
        """Mark the vulnerable one-owner reading only after the client waits.

        Returns
        -------
        DrainDecision
            The unchanged production decision.
        """

        def settlement_clock() -> float:
            """Freeze the first completed reading for the overlap assertion.

            Returns
            -------
            float
                The time sampled after the first successful probe.
            """
            nonlocal frozen
            if frozen is None:
                frozen = clock()
            return frozen

        armed = Path(waiting).exists()
        decision = original(read, groups, since=since, clock=settlement_clock)
        covered = decision.owners == 1 and decision.reading.active_compiles == 1
        if armed and covered:
            Path(observed).touch()
        return decision

    with mock.patch.object(server_drain, "drain_decision", observed_read):
        sys.exit(service.main(["--config", config]))
