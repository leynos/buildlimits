"""Validate proxy notes and count each decoded lookup once.

The adapter sends bounded timing and closed resolution-failure notes through
the compile request environment. ``requesters.Requests.accept`` feeds decoded
notes here before placement, so refusals and cancellations remain visible.
``ProxyObservations.receive`` updates supervisor-lifetime totals and returns
the fixed fields for the one ``proxy_lookup`` metric; status reads the same
``ProxySummary`` without counting again. Only valid identifiers in the bounded
retry window are deduplicated; missing or invalid identifiers and retries after
eviction can count again. Malformed notes never become labels or affect
admission.

The wire names, duration ceiling and failure vocabulary come from
``compiler_resolution``. Counter saturation uses ``metrics_schema.MAX_COUNTER``.
"""

import collections
import dataclasses as dc
import typing as typ

from buildlimits.compiler_resolution import (
    MAX_PROXY_MS,
    PROXY_ID_VARIABLE,
    PROXY_MS_VARIABLE,
    RESOLUTION_FAILURES,
    UNRESOLVED_VARIABLE,
)
from buildlimits.metrics_schema import MAX_COUNTER

if typ.TYPE_CHECKING:
    import collections.abc as cabc


RETRY_WINDOW = 4096
IDENTITY_LENGTH = 32


def _proxy_elapsed_ms(raw: str) -> int | None:
    """Parse bounded proxy timing from its decimal environment representation.

    Returns
    -------
    int | None
        Parsed milliseconds, or ``None`` for a malformed or excessive value.

    Examples
    --------
    ``"31"`` returns ``31``. ``"31ms"`` returns ``None``.
    """
    if len(raw) > len(str(MAX_PROXY_MS)):
        return None
    if not raw.isascii() or not raw.isdecimal():
        return None
    elapsed = int(raw)
    if elapsed > MAX_PROXY_MS:
        return None
    return elapsed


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
class _Sample:
    """One validated observation, with no free-form labels."""

    elapsed: int | None
    reason: str | None


def _sample(env: cabc.Mapping[str, str]) -> _Sample | None:
    """Return a validated note, ignoring absent and malformed observations.

    Returns
    -------
    _Sample | None
        A validated elapsed time or failure, or neither when absent.
    """
    reason = env.get(UNRESOLVED_VARIABLE)
    raw = env.get(PROXY_MS_VARIABLE)
    if reason is not None and reason not in RESOLUTION_FAILURES:
        return None
    if raw is None:
        return _Sample(None, reason) if reason is not None else None
    elapsed = _proxy_elapsed_ms(raw)
    return _Sample(elapsed, reason) if elapsed is not None else None


def _sample_fields(note: _Sample) -> dict[str, object]:
    """Project one validated lookup into the fixed metric vocabulary.

    Returns
    -------
    dict[str, object]
        For example, a 31 ms lookup contributes ``proxy_seconds=0.031``.
    """
    fields: dict[str, object] = {}
    if note.elapsed is not None:
        fields["proxy_seconds"] = note.elapsed / 1000
    if note.reason is not None:
        fields["resolution_failure"] = note.reason
    return fields


class ProxyObservations:
    """Separate the bounded retry window from the public status summary."""

    def __init__(self) -> None:
        """Start a new supervisor lifetime."""
        self.summary = ProxySummary()
        self._recent: collections.OrderedDict[str, None] = collections.OrderedDict()

    def receive(self, env: cabc.Mapping[str, str]) -> dict[str, object] | None:
        """Count and return a decoded lookup once, before queueing or refusal.

        Parameters
        ----------
        env : Mapping[str, str]
            Bounded notes from a complete decoded compile declaration.

        Returns
        -------
        dict[str, object] | None
            Fixed metric fields for the first valid observation, or ``None``
            when the note is absent, malformed or an in-window retry.
        """
        note = _sample(env)
        if note is None:
            return None
        identity = env.get(PROXY_ID_VARIABLE, "")
        repeated = self.is_repeat(identity)
        self.remember(identity)
        if repeated:
            return None
        summary = self.summary
        if note.elapsed is not None:
            summary.count = min(MAX_COUNTER, summary.count + 1)
            summary.total_ms = min(MAX_COUNTER, summary.total_ms + note.elapsed)
            summary.max_ms = max(summary.max_ms, note.elapsed)
        if note.reason is not None:
            failures = summary.failures
            failures[note.reason] = min(MAX_COUNTER, failures.get(note.reason, 0) + 1)
        return _sample_fields(note)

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
