"""Deliver metric diagnostics only when their sink is safe for the caller."""

import contextlib
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

type WarningCallback = cabc.Callable[[str], None]


def deliver_warning(
    callback: WarningCallback | None,
    message: str,
    *,
    suppress: bool,
) -> None:
    """Deliver one metric warning when it cannot block supervisor progress.

    Parameters
    ----------
    callback : WarningCallback | None
        The best-effort diagnostic sink.
    message : str
        The bounded warning text.
    suppress : bool
        Whether the caller runs in the event loop and shares its diagnostic
        stream. Such a warning is dropped because a background write to that
        stream can hold a later event-loop write behind the stream lock.
    """
    if suppress or callback is None:
        return
    _write_warning(callback, message)


def _write_warning(callback: WarningCallback, message: str) -> None:
    """Call the diagnostic sink without changing metric or admission policy."""
    with contextlib.suppress(Exception):
        callback(message)
