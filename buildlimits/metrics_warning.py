"""Deliver best-effort metric diagnostics without holding admission."""

import contextlib
import threading
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

type WarningCallback = cabc.Callable[[str], None]


def deliver_warning(
    callback: WarningCallback | None,
    message: str,
    *,
    deferred: bool,
) -> None:
    """Deliver one metric warning inline or on a daemon thread.

    Parameters
    ----------
    callback : WarningCallback | None
        The best-effort diagnostic sink.
    message : str
        The bounded warning text.
    deferred : bool
        Whether to start the sink outside the caller's admission path.
    """
    if deferred and callback is not None:
        with contextlib.suppress(OSError, RuntimeError):
            threading.Thread(
                target=_write_warning,
                args=(callback, message),
                daemon=True,
            ).start()
        return
    if callback is not None:
        _write_warning(callback, message)


def _write_warning(callback: WarningCallback, message: str) -> None:
    """Call the diagnostic sink without changing metric or admission policy."""
    with contextlib.suppress(Exception):
        callback(message)
