"""Observe cancellation and transport failures in the admission loop.

The adapter supplies transition and interruption callbacks. Signal handler
installation stays in adapter_signals and only the metrics owner decides
whether a fatal signal requires immediate summary emission.
"""

import contextlib
import typing as typ

from buildlimits.adapter_connection import AdapterError
from buildlimits.protocol import ProtocolError

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class InterruptionObserver:
    """Map signal and keyboard interruption to their lifecycle callbacks."""

    def __init__(
        self,
        on_signal: cabc.Callable[[], None],
        on_keyboard: cabc.Callable[[], None],
        on_signal_cancelled: cabc.Callable[[], None] | None = None,
    ) -> None:
        """Keep distinct finalization callbacks for the two interruption paths."""
        self._on_signal = on_signal
        self._on_keyboard = on_keyboard
        self._on_signal_cancelled = on_signal_cancelled

    def __call__(self, source: typ.Literal["signal", "keyboard"]) -> None:
        """Apply the summary action selected by the interruption source."""
        match source:
            case "signal":
                self.on_signal()
            case "keyboard":
                self._on_keyboard()

    def on_signal(self) -> None:
        """Finalize signal metrics before reporting the cancellation event."""
        self._on_signal()
        if self._on_signal_cancelled is not None:
            self._on_signal_cancelled()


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
        ``InterruptionObserver`` to bind separate signal and keyboard actions.

    Yields
    ------
    None
        The admission attempt with lifecycle failure handling installed.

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
    try:
        yield
    except KeyboardInterrupt:
        interrupted("keyboard")
        observe("cancelled")
        raise
    except AdapterError, OSError, ProtocolError:
        observe("failed")
        raise
