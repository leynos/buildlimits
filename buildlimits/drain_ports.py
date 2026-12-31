"""The narrow ports the server-drain policy reads and commands.

Each protocol names one capability, not a whole collaborator: the cache probe
that supplies one reading, the admission ledger that selects and releases
tokens, the monotonic clock, the retained-drain age, the diagnostic journal,
the probe observer and the operator-action outlook. :class:`DrainCommandPorts`
bundles exactly those ports for one command call, so a caller can satisfy it
with a handful of fakes instead of constructing
:class:`buildlimits.server_watch.ServerWatch`.
"""

import dataclasses as dc
import typing as typ

from buildlimits.journal_priority import Priority

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission import Effect, Group
    from buildlimits.admission_state import Counts, GroupId
    from buildlimits.cache_backend import DrainObservation
    from buildlimits.metrics import MetricsPort


class AdmissionReleasePort(typ.Protocol):
    """The admission facts the drain command reads and the verb it commands."""

    @property
    def groups(self) -> cabc.Mapping[GroupId, Group]:
        """The live groups, by identifier."""
        ...

    def counts(self) -> Counts:
        """Snapshot the admission gauges for the release metrics."""
        ...

    def release_drained(self, groups: cabc.Sequence[Group]) -> list[Effect]:
        """Remove supplied current server-drain identities synchronously.

        Return one token per removed group. The command validates identities
        before preparing diagnostics, and no collaborator may change the
        ledger between preparation and this call.
        """
        ...


class DrainProbePort(typ.Protocol):
    """The one cache reading a drain decision consumes."""

    def drain_observation(self) -> DrainObservation:
        """Report visible work, or prove the service stopped and empty."""
        ...


class DrainObserverPort(typ.Protocol):
    """The probe observer the drain command wraps its one reading in."""

    def call[T](
        self,
        operation: str,
        action: cabc.Callable[[], T],
        *,
        pending: cabc.Callable[[T], bool] | None = None,
    ) -> T:
        """Run one observed action and return its result unchanged."""
        ...


class DrainAgePort(typ.Protocol):
    """The retained-drain age the command can only break."""

    def reset(self) -> None:
        """Break the current run so a later drain starts its own age."""
        ...


class JournalPort(typ.Protocol):
    """The diagnostic sink the drain policy writes through."""

    def write(self, message: str, *, priority: Priority = Priority.INFO) -> None:
        """Write one diagnostic line at ``priority``, without failing the policy."""
        ...


@dc.dataclass(frozen=True, slots=True)
class DrainReportPorts:
    """The sinks and bounded cache name needed by diagnostic reporting alone."""

    metrics: MetricsPort
    journal: JournalPort
    cache_name: str


@dc.dataclass(frozen=True, slots=True)
class DrainCommandPorts:
    """The narrow collaborators one drain command acts through.

    Attributes
    ----------
    probe : DrainProbePort
        The detached cache reading the decision consumes once.
    ledger : AdmissionReleasePort
        The admission groups, gauges and the release verb.
    metrics : MetricsPort
        Failure-isolated event sink for release and load transitions.
    journal : JournalPort
        Diagnostic sink for release and fault wording.
    clock : Callable[[], float]
        Monotonic time bounding probe retries and reading the release.
    drain_age : DrainAgePort
        The retained-drain age shared with the recovery trigger.
    observer : DrainObserverPort
        Operation observer wrapping the probe; it never changes the result.
    automatic_recovery_pending : Callable[[], bool]
        Whether the supervisor will recover without an operator, which chooses
        the journal wording for its guidance.
    cache_name : str
        The configured cache's name for journal and status wording.
    settlement_clock : Callable[[], float]
        Time for settlement and interrupted-interval reporting. Retry gates use clock.
        Diagnostic delivery booleans are intentionally discarded by the command.
        Lost emissions are observations and never retried as control operations.
    """

    probe: DrainProbePort
    ledger: AdmissionReleasePort
    metrics: MetricsPort
    journal: JournalPort
    clock: cabc.Callable[[], float]
    settlement_clock: cabc.Callable[[], float]
    drain_age: DrainAgePort
    observer: DrainObserverPort
    automatic_recovery_pending: cabc.Callable[[], bool]
    cache_name: str

    @property
    def reporting(self) -> DrainReportPorts:
        """Capture reporting capabilities without ledger or control operations."""
        return DrainReportPorts(self.metrics, self.journal, self.cache_name)


@dc.dataclass(frozen=True, slots=True)
class DrainFaultPorts:
    """The collaborators one drain-fault report needs.

    Attributes
    ----------
    clock : Callable[[], float]
        Monotonic time that sets the retry deadline.
    journal : JournalPort
        Diagnostic sink for the fault and its operator guidance.
    automatic_recovery_pending : Callable[[], bool]
        Whether the supervisor will recover without an operator.
    """

    clock: cabc.Callable[[], float]
    journal: JournalPort
    automatic_recovery_pending: cabc.Callable[[], bool]
