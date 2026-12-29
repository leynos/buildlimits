"""Count typed proxy observations independently of delivery and outcome recording.

ProxyObservations owns supervisor-lifetime totals and the bounded retry window.
Valid identities deduplicate only while resident. Missing or invalid identities
and retries after eviction count again. The request adapter proxy_notes owns
wire decoding and metric field projection. Status reads ProxySummary without
counting again. The composition root supplies the counter ceiling.
"""

import collections
import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    from buildlimits.compiler_resolution import ResolutionFailure

RETRY_WINDOW = 4096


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
    """Typed sample constructed after proxy_notes validates timing and reason."""

    elapsed: int | None
    reason: ResolutionFailure | None


@dc.dataclass(frozen=True, slots=True)
class RetryIdentity:
    """Opaque retry identity constructed after adapter wire validation."""

    value: str


class ProxyObservations:
    """Separate the bounded retry window from the public status summary."""

    def __init__(
        self, *, counter_ceiling: int, retry_window: int = RETRY_WINDOW
    ) -> None:
        """Start a new supervisor lifetime."""
        self.retry_window = retry_window
        self.counter_ceiling = counter_ceiling
        self.summary = ProxySummary()
        self._recent: collections.OrderedDict[RetryIdentity, None] = (
            collections.OrderedDict()
        )

    def receive(self, note: ProxySample, identity: RetryIdentity | None) -> bool:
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
            summary.count = min(self.counter_ceiling, summary.count + 1)
            summary.total_ms = min(
                self.counter_ceiling, summary.total_ms + note.elapsed
            )
            summary.max_ms = max(summary.max_ms, note.elapsed)
        if note.reason is not None:
            failures = summary.failures
            failures[note.reason] = min(
                self.counter_ceiling, failures.get(note.reason, 0) + 1
            )
        return True

    def is_repeat(self, identity: RetryIdentity | None) -> bool:
        """Check whether a valid identifier is still in the retry window.

        Parameters
        ----------
        identity : RetryIdentity | None
            Adapter-validated identity, or None when absent or malformed.

        Returns
        -------
        bool
            Whether this identifier was already in the retry window.
        """
        return identity is not None and identity in self._recent

    def remember(self, identity: RetryIdentity | None) -> None:
        """Refresh or insert one valid identifier and evict the oldest entry.

        Invalid identifiers are intentionally ignored because they cannot
        safely identify a retry.

        Parameters
        ----------
        identity : RetryIdentity | None
            Adapter-validated identity, or None when absent or malformed.
        """
        if identity is None:
            return
        if identity in self._recent:
            self._recent.move_to_end(identity)
            return
        self._recent[identity] = None
        if len(self._recent) > self.retry_window:
            self._recent.popitem(last=False)
