"""Read recovery snapshots without invoking the effect driver.

The status producer, command response and acceptance harness use this view.
It reads the transaction and admission observations supplied at construction,
then delegates projection to recovery_outlook.
"""

import dataclasses as dc
import typing as typ

from buildlimits import recovery_outlook, status_snapshot

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission import Counts
    from buildlimits.cache_recovery import RecoveryInputs, Transaction


@dc.dataclass(frozen=True, slots=True)
class RecoveryView:
    """Project shared state, e.g. describe(10.0) observes one monotonic instant."""

    transaction: Transaction
    inputs: RecoveryInputs
    elapsed: cabc.Callable[[float], float]

    def outlook(
        self, now: float, *, counts: Counts | None = None
    ) -> recovery_outlook.Outlook:
        """Read eligibility at one instant without issuing an operation.

        Returns
        -------
        recovery_outlook.Outlook
            Pending work and eligibility.
        """
        reading = self.inputs.reading(
            self.transaction, now, self.elapsed(now), counts=counts
        )
        return recovery_outlook.project(self.transaction.state, reading)

    def describe(self, now: float) -> dict[str, object]:
        """Build status from the same state and reading.

        Returns
        -------
        dict[str, object]
            Recovery status fields with raw fault text.
        """
        state = self.transaction.state
        reading = self.inputs.reading(self.transaction, now, self.elapsed(now))
        view = recovery_outlook.project(state, reading)
        return status_snapshot.recovery_document(
            recovery_outlook.RecoverySnapshot(now, state, view)
        ) | {"last_fault": state.last_fault}
