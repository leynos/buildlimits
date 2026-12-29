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
