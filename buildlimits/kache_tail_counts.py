"""Evidence counters shared by the tail cursor and event buffer."""

_COUNTS = (
    "events",
    "malformed",
    "resyncs",
    "overflow",
    "unclaimed",
    "read_errors",
)


class TailCounts:
    """Own mutable cumulative evidence counts for one event source."""

    def __init__(self) -> None:
        """Initialize each closed counter to zero."""
        self.values: dict[str, int] = dict.fromkeys(_COUNTS, 0)

    def record_read_error(self) -> None:
        """Count one failed anchor or refresh operation.

        For example, an unavailable initial log contributes one read error.
        """
        self.values["read_errors"] += 1
