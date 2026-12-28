"""The dependency bundle one request table reports its work through.

:class:`RequestObservation` carries the optional collaborators a
:class:`buildlimits.requesters.Requests` table uses. ``metrics`` records
terminal outcomes, ``lines`` writes routine journal lines, ``diagnostic_writer``
writes warnings, and ``context_sample`` supplies the current process sample for
admission.
:class:`buildlimits.supervisor.Supervisor` builds the bundle and ``Requests``
receives it. An absent field uses the default the class documentation describes,
so a caller supplies only what it wants to observe.
"""

import dataclasses
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.attribute_policy import CompileContext
    from buildlimits.journal_policy import RoutineLineWriter
    from buildlimits.journal_priority import Priority
    from buildlimits.metrics import MetricsPort


class DiagnosticWriter(typ.Protocol):
    """Write a diagnostic at an explicit journal priority."""

    def __call__(self, message: str, *, priority: Priority) -> None:
        """Write one line without swallowing a failed journal operation."""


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
    diagnostic_writer : DiagnosticWriter | None
        Warning writer; absent uses the journal's standard error writer.
    context_sample : Callable[[], CompileContext] | None
        Current nice and resource-limit sampler; absent samples the supervisor
        process through ``attributes.sample_compile_context``.
    """

    metrics: MetricsPort | None = None
    lines: RoutineLineWriter | None = None
    diagnostic_writer: DiagnosticWriter | None = None
    context_sample: cabc.Callable[[], CompileContext] | None = None
