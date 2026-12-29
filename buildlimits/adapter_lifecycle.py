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
from buildlimits.attributes import AttributeCaptureError
from buildlimits.protocol import ProtocolError

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.heartbeat_writer import ProgressWriter


@dataclasses.dataclass(slots=True)
class FailureDiagnostic:
    """Offer one bounded CLI diagnostic without choosing an exit status.

    For example, FailureDiagnostic().offer(writer, error) submits one warning
    before metrics finalize, using the writer's existing 50 ms budget.
    """

    reported: bool = dataclasses.field(default=False, init=False)

    def offer(self, writer: ProgressWriter, error: Exception) -> None:
        """Offer the first failure, e.g. repeated unwind paths stay silent."""
        if not self.reported:
            self.reported = True
            writer.diagnostic(f"build-limits: {error}")


@dataclasses.dataclass(frozen=True, slots=True)
class RunObservation:
    """Bind presentation and a concrete bounded failure diagnostic.

    For example, RunObservation(failure_diagnostic=FailureDiagnostic())
    offers an admission error before summary finalization while run still raises.
    Arbitrary observer callbacks are rejected without executing them.
    """

    presentation: Presentation = dataclasses.field(default_factory=Presentation)
    failure_diagnostic: FailureDiagnostic | None = None

    def __post_init__(self) -> None:
        """Reject callback or subclass substitution at the diagnostic boundary.

        Raises
        ------
        TypeError
            If the failure reporter is not the concrete bounded diagnostic.
        """
        if (
            self.failure_diagnostic is not None
            and type(self.failure_diagnostic) is not FailureDiagnostic
        ):
            msg = "failure_diagnostic must be concrete FailureDiagnostic"
            raise TypeError(msg)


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
        attribute-capture, transport or protocol error.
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
    AttributeCaptureError
        If the compiler request attributes cannot be captured.
    KeyboardInterrupt
        If the interpreter interrupts the invocation.
    """
    try:
        yield
    except KeyboardInterrupt:
        on_keyboard()
        observe("cancelled")
        raise
    except AdapterError, AttributeCaptureError, OSError, ProtocolError:
        observe("failed")
        raise
