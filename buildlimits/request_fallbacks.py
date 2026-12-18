"""Count the cached requests left to the counter window, by closed reason."""


class FallbackCounter:
    """Tally launches that could not be labelled, keyed by their closed reason.

    The counts are reported beside the label rate so an operator can see why a
    request was not labelled. One counter is shared by the units that can
    decide a request falls back, so the status line reads a single source.
    """

    def __init__(self) -> None:
        """Start with no fallbacks."""
        self.counts: dict[str, int] = {}

    def record(self, reason: str) -> None:
        """Count one fallback under ``reason``."""
        self.counts[reason] = self.counts.get(reason, 0) + 1
