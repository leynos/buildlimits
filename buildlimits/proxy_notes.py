"""Decode optional request proxy notes and project fixed metric fields.

This request adapter validates wire vocabulary before passing typed samples to
ProxyObservations. Malformed notes are ignored without affecting admission.
"""

import typing as typ

from buildlimits.proxy_observation import ProxyObservations, ProxySample, RetryIdentity

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.compiler_resolution import ResolutionFailure


PROXY_ID_VARIABLE = "BUILD_LIMITS_PROXY_ID"
PROXY_MS_VARIABLE = "BUILD_LIMITS_PROXY_MS"
MAX_PROXY_MS = 60_000
"""Allow for scheduler delay beyond the ten-second subprocess timeout."""


UNRESOLVED_VARIABLE = "BUILD_LIMITS_COMPILER_UNRESOLVED"
IDENTITY_LENGTH = 32
_FAILURES = frozenset({
    "no_compiler",
    "toolchain_argument",
    "proxy_unanswered",
    "proxy_answer_unusable",
    "proxy_check_failed",
})


def retry_identity(raw: str) -> RetryIdentity | None:
    """Validate the adapter wire token before entering the domain retry window.

    Returns
    -------
    RetryIdentity | None
        A typed identity for 32 lowercase hexadecimal characters, else None.
    """
    if len(raw) != IDENTITY_LENGTH or not set(raw) <= set("0123456789abcdef"):
        return None
    return RetryIdentity(raw)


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
    if reason is not None and reason not in _FAILURES:
        return None
    if raw is None:
        return (
            ProxySample(None, typ.cast("ResolutionFailure", reason))
            if reason is not None
            else None
        )
    elapsed = _proxy_elapsed_ms(raw)
    return (
        ProxySample(elapsed, typ.cast("ResolutionFailure | None", reason))
        if elapsed is not None
        else None
    )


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


def observe_proxy_fields(
    proxy: ProxyObservations, env: cabc.Mapping[str, str]
) -> dict[str, object] | None:
    """Count valid request notes and project accepted samples into metric fields.

    Returns
    -------
    dict[str, object] | None
        Fixed fields, or None for absent, invalid or in-window repeated notes.
    """
    note = _sample(env)
    if note is None or not proxy.receive(
        note, retry_identity(env.get(PROXY_ID_VARIABLE, ""))
    ):
        return None
    return _sample_fields(note)


def without_resolution_notes(env: cabc.Mapping[str, str]) -> dict[str, str]:
    """Strip adapter observations before another lookup or compiler launch.

    Returns
    -------
    dict[str, str]
        A fresh environment retaining compiler and marker choices for the
        caller to handle. For example, a proxy duration is never forwarded.
    """
    clean = dict(env)
    for name in (PROXY_ID_VARIABLE, PROXY_MS_VARIABLE, UNRESOLVED_VARIABLE):
        clean.pop(name, None)
    return clean
