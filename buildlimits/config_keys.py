"""Reject a written supervisor setting that the chosen mode cannot use.

Every key is optional, so what is invalid is decided by the keys the operator
actually wrote, not by a difference from the defaults. A key that would look
accepted and then do nothing is worse than an error: it hides a mode that was
not the one intended. The check returns its message rather than raising, so
this module need not import :class:`buildlimits.config.ConfigError`.
"""

import typing as typ

from buildlimits import config_retention

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# Settings that only mean something in one cache mode. ``cache_recovery`` is
# deliberately absent: ``starved`` is the default, so rejecting it in kache
# mode would make the default configuration invalid on every kache host. It
# stays accepted and inert instead; see ADR 006.
_MODE_KEYS: dict[str, frozenset[str]] = {
    "sccache": frozenset({"sccache_executable", "sccache_unit", "sccache_socket"}),
    "kache": frozenset({"kache_executable", "kache_socket", "kache_cache_dir"}),
}


def foreign_key_error(values: cabc.Mapping[str, object]) -> str | None:
    """Return the error for a written setting the chosen cache mode cannot use.

    Every key is optional, so what is invalid is decided by the keys the
    operator actually wrote, not by a difference from the defaults. A key that
    would look accepted and then do nothing is worse than an error: it hides a
    mode that was not the one intended.

    Only a clash between two cache backends is an error. ``direct`` names no
    backend, so it owns no keys and a backend's settings are merely inert
    there, as ``sccache_socket`` has always been.

    Parameters
    ----------
    values : Mapping[str, object]
        The converted settings, keyed as written in the document.

    Returns
    -------
    str | None
        The message to raise as a ``ConfigError``, or ``None`` when every
        written key suits the selected mode.
    """
    retention_error = config_retention.reject_written_keys(values)
    if retention_error is not None:
        return retention_error
    mode = values.get("cache_mode", "sccache")
    if mode not in _MODE_KEYS:
        # ``validate`` owns an unknown mode's message, and ``direct`` owns no
        # keys to clash with.
        return None
    for owner, keys in _MODE_KEYS.items():
        if owner == mode:
            continue
        for key in keys & values.keys():
            return (
                f"setting {key!r} is only valid when cache_mode is "
                f"{owner!r}, not {mode!r}"
            )
    return None
