"""Which written settings belong to which cache mode.

Every setting is optional, so "invalid for the mode" is decided by the keys the
operator actually wrote, not by a difference from the defaults. A key that
would look accepted and then do nothing is worse than an error: it hides a mode
that was not the one intended.

Only a clash between two cache backends is an error. ``direct`` names no
backend, so it owns no keys and a backend's settings are merely inert there, as
``sccache_socket`` has always been.

The table lives here rather than in :mod:`buildlimits.config` so that the
loader stays inside the project's file-length limit. It has no dependency on
the loader; :func:`foreign_key_error` returns the message the loader raises.
"""

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: The settings each cache mode owns. A key listed for one backend is rejected
#: when another backend is selected. ``cache_recovery`` is deliberately absent:
#: ``starved`` is the default, so rejecting it in an in-scope mode would make
#: the default configuration invalid on every such host. It stays accepted and
#: inert instead; see ADR 006 and ADR 014.
MODE_KEYS: dict[str, frozenset[str]] = {
    "sccache": frozenset({"sccache_executable", "sccache_unit", "sccache_socket"}),
    "kache": frozenset({"kache_executable", "kache_socket", "kache_cache_dir"}),
    "trucker": frozenset({"trucker_executable", "trucker_cache_home"}),
}


def foreign_key_error(values: cabc.Mapping[str, object]) -> str | None:
    """Describe a written setting the chosen cache mode cannot use.

    Parameters
    ----------
    values : Mapping[str, object]
        The converted settings, keyed as written in the document.

    Returns
    -------
    str | None
        The refusal message, or ``None`` when no backend's key clashes with the
        selected mode.

    Examples
    --------
    >>> foreign_key_error({"cache_mode": "trucker", "sccache_unit": "x"})
    "setting 'sccache_unit' is only valid when cache_mode is 'sccache', not 'trucker'"
    >>> foreign_key_error({"cache_mode": "direct", "kache_cache_dir": "/x"}) is None
    True
    """
    mode = values.get("cache_mode", "sccache")
    if mode not in MODE_KEYS:
        # ``validate`` owns an unknown mode's message, and ``direct`` owns no
        # keys to clash with.
        return None
    for owner, keys in MODE_KEYS.items():
        if owner == mode:
            continue
        for key in keys & values.keys():
            return (
                f"setting {key!r} is only valid when cache_mode is "
                f"{owner!r}, not {mode!r}"
            )
    return None
