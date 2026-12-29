"""Deliver best-effort metric diagnostics without changing admission policy.

Metrics calls deliver_warning with the callback supplied by its composition
owner. Supervisor telemetry normally supplies the native journal warning sink.
Callback failures are isolated so admission does not depend on diagnostics.
"""

import contextlib
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

type WarningCallback = cabc.Callable[[str], None]


def deliver_warning(
    callback: WarningCallback | None,
    message: str,
) -> None:
    """Deliver one metric warning through its injected diagnostic sink.

    Parameters
    ----------
    callback : WarningCallback | None
        The best-effort diagnostic sink.
    message : str
        The bounded warning text.
    """
    if callback is not None:
        _write_warning(callback, message)


def _write_warning(callback: WarningCallback, message: str) -> None:
    """Call the diagnostic sink without changing metric or admission policy."""
    with contextlib.suppress(Exception):
        callback(message)
