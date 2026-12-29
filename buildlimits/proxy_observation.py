"""Count typed proxy observations independently of delivery and outcome recording.

ProxyObservations owns supervisor-lifetime totals and the bounded retry window.
Valid identities deduplicate only while resident. Missing or invalid identities
and retries after eviction count again. The request adapter proxy_notes owns
wire decoding and metric field projection. Status reads ProxySummary without
counting again. Counter saturation uses metrics_schema.MAX_COUNTER.
"""

import collections
import dataclasses as dc

from buildlimits.metrics_schema import MAX_COUNTER

RETRY_WINDOW = 4096
IDENTITY_LENGTH = 32


@dc.dataclass(slots=True)
class ProxySummary:
    """Supervisor-lifetime totals, independent of cache outcome recording.

    Parameters
    ----------
    count : int
        Number of observations carrying valid timing.
    total_ms : int
        Saturating total of observed milliseconds.
    max_ms : int
        Largest valid timed observation.
    failures : dict[str, int]
        Counts by closed failure reason, including failures without timing.
        These counters need not describe the same population as count.
    """

    count: int = 0
    total_ms: int = 0
    max_ms: int = 0
    failures: dict[str, int] = dc.field(default_factory=dict)


@dc.dataclass(frozen=True, slots=True)
class ProxySample:
    """One validated observation, with no free-form labels."""

    elapsed: int | None
    reason: str | None


class ProxyObservations:
    """Separate the bounded retry window from the public status summary."""

    def __init__(self) -> None:
        """Start a new supervisor lifetime."""
        self.summary = ProxySummary()
        self._recent: collections.OrderedDict[str, None] = collections.OrderedDict()

    def receive(self, note: ProxySample, identity: str) -> bool:
        """Count a typed lookup unless its valid identity remains in the retry window.

        Missing or invalid identities and retries after eviction can count again.

        Returns
        -------
        bool
            Whether this sample was accepted into the lifetime summary.
        """
        repeated = self.is_repeat(identity)
        self.remember(identity)
        if repeated:
            return False
        summary = self.summary
        if note.elapsed is not None:
            summary.count = min(MAX_COUNTER, summary.count + 1)
            summary.total_ms = min(MAX_COUNTER, summary.total_ms + note.elapsed)
            summary.max_ms = max(summary.max_ms, note.elapsed)
        if note.reason is not None:
            failures = summary.failures
            failures[note.reason] = min(MAX_COUNTER, failures.get(note.reason, 0) + 1)
        return True

    def is_repeat(self, identity: str) -> bool:
        """Check whether a valid identifier is still in the retry window.

        Parameters
        ----------
        identity : str
            Adapter observation token, ignored when malformed.

        Returns
        -------
        bool
            Whether this identifier was already in the retry window.
        """
        return self._valid_identity(identity) and identity in self._recent

    def remember(self, identity: str) -> None:
        """Refresh or insert one valid identifier and evict the oldest entry.

        Invalid identifiers are intentionally ignored because they cannot
        safely identify a retry.

        Parameters
        ----------
        identity : str
            Adapter observation token, ignored when malformed.
        """
        if not self._valid_identity(identity):
            return
        if identity in self._recent:
            self._recent.move_to_end(identity)
            return
        self._recent[identity] = None
        if len(self._recent) > RETRY_WINDOW:
            self._recent.popitem(last=False)

    @staticmethod
    def _valid_identity(identity: str) -> bool:
        """Accept only the adapter's fixed-size lowercase hexadecimal token.

        Returns
        -------
        bool
            Whether the identity has the expected length and alphabet.
        """
        return len(identity) == IDENTITY_LENGTH and set(identity) <= set(
            "0123456789abcdef"
        )
