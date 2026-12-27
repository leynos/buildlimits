"""Validate adapter notes and retain constant-space resolution totals."""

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
    """Supervisor-lifetime totals, independent of cache outcome recording."""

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

        Returns
        -------
        dict[str, object] | None
            Fixed metric fields for the first valid observation, or ``None``
            when the note is absent, malformed or an in-window retry.
        """
        note = _sample(env)
        if note is None or self._repeated(env.get(PROXY_ID_VARIABLE, "")):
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

    def _repeated(self, identity: str) -> bool:
        """Refresh recent identifiers without retaining arbitrary request data.

        Returns
        -------
        bool
            Whether this identifier was already in the retry window.
        """
        if len(identity) != IDENTITY_LENGTH or not set(identity) <= set(
            "0123456789abcdef"
        ):
            return False
        if identity in self._recent:
            self._recent.move_to_end(identity)
            return True
        self._recent[identity] = None
        if len(self._recent) > RETRY_WINDOW:
            self._recent.popitem(last=False)
        return False
