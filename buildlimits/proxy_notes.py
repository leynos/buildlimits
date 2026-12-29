"""Decode optional request proxy notes and project fixed metric fields.

This request adapter validates wire vocabulary before passing typed samples to
ProxyObservations. Malformed notes are ignored without affecting admission.
"""

import typing as typ

from buildlimits.compiler_resolution import (
    MAX_PROXY_MS,
    PROXY_ID_VARIABLE,
    PROXY_MS_VARIABLE,
    RESOLUTION_FAILURES,
    UNRESOLVED_VARIABLE,
)
from buildlimits.proxy_observation import ProxyObservations, ProxySample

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


def _sample(env: cabc.Mapping[str, str]) -> ProxySample | None:
    """Return a validated note, ignoring absent and malformed observations.

    Returns
    -------
    ProxySample | None
        A validated elapsed time or failure, or neither when absent.
    """
    reason = env.get(UNRESOLVED_VARIABLE)
    raw = env.get(PROXY_MS_VARIABLE)
    if reason is not None and reason not in RESOLUTION_FAILURES:
        return None
    if raw is None:
        return ProxySample(None, reason) if reason is not None else None
    elapsed = _proxy_elapsed_ms(raw)
    return ProxySample(elapsed, reason) if elapsed is not None else None


def _sample_fields(note: ProxySample) -> dict[str, object]:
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


def proxy_fields(
    proxy: ProxyObservations, env: cabc.Mapping[str, str]
) -> dict[str, object] | None:
    """Count valid request notes and project accepted samples into metric fields.

    Returns
    -------
    dict[str, object] | None
        Fixed fields, or None for absent, invalid or in-window repeated notes.
    """
    note = _sample(env)
    if note is None or not proxy.receive(note, env.get(PROXY_ID_VARIABLE, "")):
        return None
    return _sample_fields(note)
