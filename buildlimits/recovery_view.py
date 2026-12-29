"""Read recovery snapshots without invoking the effect driver.

The status producer, command response and acceptance harness use this view.
It reads the transaction and admission observations supplied at construction,
then delegates projection to recovery_outlook.
"""

import dataclasses as dc
import typing as typ

from buildlimits import recovery_outlook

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

    def describe(self, now: float) -> recovery_outlook.RecoverySnapshot:
        """Build status from the same state and reading.

        Returns
        -------
        recovery_outlook.RecoverySnapshot
            Transaction state and outlook with raw fault text.
        """
        state = self.transaction.state
        reading = self.inputs.reading(self.transaction, now, self.elapsed(now))
        view = recovery_outlook.project(state, reading)
        return recovery_outlook.RecoverySnapshot(
            now, state, view, diagnostic_text=self.transaction.diagnostic_text
        )
