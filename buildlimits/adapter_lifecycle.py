"""Observe cancellation and transport failures in the admission loop.

The adapter supplies transition and interruption callbacks. Signal handler
installation stays in adapter_signals and only the metrics owner decides
whether a fatal signal requires immediate summary emission.
"""

import contextlib
import dataclasses
import typing as typ

from buildlimits.adapter_connection import AdapterError
from buildlimits.adapter_observation import Presentation
from buildlimits.protocol import ProtocolError

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@dataclasses.dataclass(frozen=True, slots=True)
class RunObservation:
    """Invocation observations without error-to-status policy.

    For example, RunObservation(observe_failure=record_error) observes an
    admission failure before summary finalization while run still raises it.
    """

    presentation: Presentation = dataclasses.field(default_factory=Presentation)
    observe_failure: cabc.Callable[[Exception], None] | None = None


@contextlib.contextmanager
def observe_progress(
    observe: cabc.Callable[[typ.Literal["cancelled", "failed"]], None],
    on_keyboard: cabc.Callable[[], None],
) -> cabc.Generator[None]:
    """Report interruption or transport failure before finalizing metrics.

    Parameters
    ----------
    observe : Callable
        Receives "cancelled" on interruption or "failed" on an adapter,
        transport or protocol error.
    on_keyboard : Callable
        Mark keyboard interruption before the cancellation observation.
        Fatal signals bypass rendering and finalize metrics directly.

    Yields
    ------
    None
        Control while keyboard and transport failures are observed.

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
        on_keyboard()
        observe("cancelled")
        raise
    except AdapterError, OSError, ProtocolError:
        observe("failed")
        raise
