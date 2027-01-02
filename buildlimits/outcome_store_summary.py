"""Lay out ``outcome_store`` records: one for a result, or one for a period."""

import typing as typ

from buildlimits.outcome_vocabulary import RECORD_SHAPE

if typ.TYPE_CHECKING:
    from buildlimits.metrics import MetricsPort
    from buildlimits.outcome_ports import StoreResult


def emit_result(metrics: MetricsPort, result: StoreResult, *, is_slow: bool) -> None:
    """Write one result's own record, with its duration when that is why."""
    metrics.emit(
        "outcome_store",
        store_operation=result.operation,
        store_reason=result.reason,
        store_records=result.records,
        store_discarded=result.discarded,
        store_events=result.events,
        **({"store_seconds": result.seconds} if is_slow else {}),
    )


class StoreTally:
    """Clean store results awaiting their period's summary.

    Examples
    --------
    >>> tally = StoreTally()
    >>> tally.add("append", 2)
    >>> bool(tally)
    True
    """

    def __init__(self) -> None:
        """Start with nothing to report."""
        self._pending: dict[str, tuple[int, int]] = {}

    def __bool__(self) -> bool:
        """Report whether a summary is owed.

        Returns
        -------
        bool
            Whether any result is waiting.
        """
        return bool(self._pending)

    def add(self, operation: str, records: int, events: int = 1) -> None:
        """Count one clean result's operations and the rows they wrote."""
        counted, total = self._pending.get(operation, (0, 0))
        self._pending[operation] = (counted + events, total + records)

    def publish(self, metrics: MetricsPort) -> None:
        """Write one record per operation, keeping any the transport refused."""
        for operation, (events, records) in sorted(self._pending.items()):
            accepted = metrics.emit(
                "outcome_store",
                store_operation=operation,
                store_reason="none",
                store_records=records,
                store_discarded=0,
                store_events=events,
                record_shape=RECORD_SHAPE,
            )
            if accepted is not False:
                del self._pending[operation]
