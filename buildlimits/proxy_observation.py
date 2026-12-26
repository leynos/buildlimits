"""Validate adapter notes and retain constant-space resolution totals."""

import dataclasses as dc
import typing as typ

from buildlimits.compiler_resolution import (
    MAX_PROXY_MS,
    PROXY_MS_VARIABLE,
    RESOLUTION_FAILURES,
    UNRESOLVED_VARIABLE,
)
from buildlimits.metrics_schema import MAX_COUNTER

if typ.TYPE_CHECKING:
    import collections.abc as cabc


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

    def observe(self, env: cabc.Mapping[str, str]) -> dict[str, object]:
        """Count a placement and return only its validated metric fields.

        Returns
        -------
        dict[str, object]
            For example, a 31 ms lookup contributes ``proxy_seconds=0.031``.
            Resolution can fail before the adapter starts a proxy.
        """
        reason = env.get(UNRESOLVED_VARIABLE)
        raw = env.get(PROXY_MS_VARIABLE)
        if reason is not None and reason not in RESOLUTION_FAILURES:
            return {}
        fields: dict[str, object] = {}
        if raw is not None:
            elapsed = _proxy_elapsed_ms(raw)
            if elapsed is None:
                return {}
            self.count = min(MAX_COUNTER, self.count + 1)
            self.total_ms = min(MAX_COUNTER, self.total_ms + elapsed)
            self.max_ms = max(self.max_ms, elapsed)
            fields["proxy_seconds"] = elapsed / 1000
        if reason is not None:
            self.failures[reason] = min(MAX_COUNTER, self.failures.get(reason, 0) + 1)
            fields["resolution_failure"] = reason
        return fields
