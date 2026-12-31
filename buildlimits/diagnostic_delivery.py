"""Isolate diagnostic sinks while preserving explicit delivery rejection.

Drain readability, release and settlement reporters share this boundary.
Only sink calls enter it. Formatting, policy and control commands stay outside.
A rejected observation is discarded and never retried as control work.
"""

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def deliver(action: cabc.Callable[[], object]) -> bool:
    """Isolate a diagnostic sink, returning False if it rejects delivery.

    For example, a closed journal returns False without changing admission.
    Formatting and policy evaluation must precede this boundary.

    Returns
    -------
    bool
        Whether the sink completed delivery.
    """
    try:
        result = action()
    except Exception:  # ruff: ignore[catch-exception-or-base-exception] - injected sinks cannot lose pending token effects.
        return False
    return result is not False
