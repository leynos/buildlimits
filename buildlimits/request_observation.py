"""The dependency bundle one request table reports its work through.

:class:`RequestObservation` carries the optional collaborators a
:class:`buildlimits.requesters.Requests` table uses. ``metrics`` is the
failure-isolated :class:`buildlimits.metrics.MetricsPort` that records terminal
outcomes. ``lines`` is the :class:`buildlimits.journal_policy.RoutineLineWriter`
that writes the supervisor's journal lines.
:class:`buildlimits.supervisor.Supervisor` builds the bundle and ``Requests``
receives it. An absent field uses the default the class documentation describes,
so a caller supplies only what it wants to observe.

``ObservationGuard`` isolates ordinary exceptions raised during one observation.
It attempts an ``observation_failure`` metric for each failure and warns only
once per operation. Request processing continues. Control signals outside
``Exception`` propagate to the caller.
"""

import contextlib
import dataclasses
import typing as typ

from buildlimits.journal import log
from buildlimits.journal_priority import Priority

if typ.TYPE_CHECKING:
    import types

    from buildlimits.journal_policy import RoutineLineWriter
    from buildlimits.metrics import MetricsPort


@dataclasses.dataclass(frozen=True, slots=True)
class RequestObservation:
    """The observation points one request table reports to.

    Parameters
    ----------
    metrics : MetricsPort | None
        Injected failure-isolated metric emitter; absent uses the default
        transport.
    lines : RoutineLineWriter | None
        The supervisor's journal writer, holding the resolved setting and the
        stream it governs; absent writes no routine line, which is the
        operator default.
    """

    metrics: MetricsPort | None = None
    lines: RoutineLineWriter | None = None


@dataclasses.dataclass(slots=True)
class ObservationGuard:
    """Contain one observation fault and warn once per operation per supervisor.

    The guard takes the current port for each use so replacement during
    supervisor configuration also applies to the failure path.
    """

    operation: str
    metrics: MetricsPort
    warned: set[str]

    def __enter__(self) -> None:
        """Begin the observation with no extra resource ownership."""

    def __exit__(
        self,
        kind: type[BaseException] | None,
        _error: BaseException | None,
        _traceback: types.TracebackType | None,
    ) -> bool:
        """Record a bounded diagnostic and let control signals propagate.

        Returns
        -------
        bool
            Whether this observation raised an ordinary exception.
        """
        if kind is None or not issubclass(kind, Exception):
            return False
        with contextlib.suppress(Exception):
            self.metrics.emit("observation_failure", operation=self.operation)
        if self.operation not in self.warned:
            self.warned.add(self.operation)
            with contextlib.suppress(Exception):
                log(
                    f"observation failed: {self.operation} ({kind.__name__})",
                    priority=Priority.WARNING,
                )
        return True
