"""Observe cancellation and transport failures in the admission loop.

The adapter supplies transition and interruption callbacks. Signal handler
installation stays in adapter_signals and only the metrics owner decides
whether a fatal signal requires immediate summary emission.
"""

import contextlib
import typing as typ

from buildlimits.adapter_connection import AdapterError
from buildlimits.adapter_signals import observe_signals
from buildlimits.protocol import ProtocolError

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def interruption_observer(
    on_signal: cabc.Callable[[], None],
    on_keyboard: cabc.Callable[[], None],
) -> cabc.Callable[[typ.Literal["signal", "keyboard"]], None]:
    """Select the explicit summary action for a lifecycle interruption.

    Parameters
    ----------
    on_signal : Callable[[], None]
        Finalizes a terminal signal summary before signal delivery.
    on_keyboard : Callable[[], None]
        Marks cancellation for the outer ``finally`` to finalize.

    Returns
    -------
    Callable[[Literal["signal", "keyboard"]], None]
        Callback compatible with ``observe_progress``.
    """

    def observe(source: typ.Literal["signal", "keyboard"]) -> None:
        """Dispatch the lifecycle's source label to its matching action."""
        match source:
            case "signal":
                on_signal()
            case "keyboard":
                on_keyboard()

    return observe


@contextlib.contextmanager
def observe_progress(
    observe: cabc.Callable[[typ.Literal["cancelled", "failed"]], None],
    interrupted: cabc.Callable[[typ.Literal["signal", "keyboard"]], None],
) -> cabc.Generator[None]:
    """Report interruption or transport failure before finalizing metrics.

    Parameters
    ----------
    observe : Callable
        Receives "cancelled" on interruption or "failed" on an adapter,
        transport or protocol error.
    interrupted : Callable
        Receives "signal" before fatal delivery or "keyboard" while
        KeyboardInterrupt unwinds, before cancellation is reported. Use
        ``interruption_observer`` to bind separate signal and keyboard actions.

    Yields
    ------
    None
        The admission attempt with signal observation installed.

    Raises
    ------
    AdapterError
        If the supervisor cannot be reached or refuses the request.
    OSError
        If the transport fails.
    ProtocolError
        If transport or framing fails.
    KeyboardInterrupt
        If the interpreter interrupts the invocation.
    """

    def cancel() -> None:
        """Record local cancellation without taking over signal delivery."""
        interrupted("signal")
        observe("cancelled")

    try:
        with observe_signals(cancel):
            yield
    except KeyboardInterrupt:
        interrupted("keyboard")
        observe("cancelled")
        raise
    except AdapterError, OSError, ProtocolError:
        observe("failed")
        raise
