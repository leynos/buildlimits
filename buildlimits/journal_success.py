"""Decide which successful operations are summarized rather than written.

A healthy host writes one record for each scope placement, quiet-point
decision and store write. No reader needs them one by one, so by default they
are counted and reported once a period. Anything else --- a failure, a
refusal, a retry or a slow operation --- keeps its own record.

Examples
--------
``journal_success_records = "each"`` restores the individual records.
"""

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.config import SupervisorConfig
    from buildlimits.metrics import MetricsPort

MODES = ("summary", "each")
SLOW_SECONDS = 1.0
"""A successful placement at least this long keeps its own span."""
RECORD_SHAPE = 2
"""The newest summarized record layout this package writes and reads."""


def journal_rules() -> tuple[tuple[cabc.Callable[[SupervisorConfig], bool], str], ...]:
    """Return the validation rules for the journal settings.

    Returns
    -------
    tuple[tuple[Callable[[SupervisorConfig], bool], str], ...]
        The rules and the message each reports when it fails.
    """
    return (
        (
            lambda config: config.journal_success_records in MODES,
            f"journal_success_records must be one of {', '.join(MODES)}",
        ),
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
