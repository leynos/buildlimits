"""The shared context and result values for one archive run.

These values are passed unchanged through every per-segment operation, so they
live apart from the operations that consume them and can be imported without
pulling in the archive filesystem machinery.
"""

import dataclasses as dc
import typing as typ

from buildlimits.retry_notice import ignore_retry
from buildlimits.utc_text import utc_now

type ClockComparison = typ.Literal["compared", "not_comparable", "no_baseline"]
"""Whether a firing's baseline and reading could be compared."""


@dc.dataclass(frozen=True, slots=True)
class ClockDecision:
    """What one firing decided about the wall clock.

    Attributes
    ----------
    skew : bool
        Whether the reading was judged to have jumped.
    suppress_age : bool
        Whether the run withholds the age bound. True exactly when ``skew``
        for a locked run, so an inspection can report the decision without
        acting on it.
    baseline_unreadable : bool
        Whether the persisted baseline could not be read.
    boot_state : BootState
        How the firing's boot-clock sources answered.
    comparison : ClockComparison
        ``compared`` when both readings carry the fields a comparison needs,
        ``not_comparable`` when a recorded baseline lacks one, and
        ``no_baseline`` when no baseline exists yet.
    """

    skew: bool = False
    suppress_age: bool = False
    baseline_unreadable: bool = False
    boot_state: BootState = "recorded"
    comparison: ClockComparison = "compared"


if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt

    from buildlimits.outcome_retention import RetentionPolicy
    from buildlimits.outcome_segments import SegmentLayout
    from buildlimits.outcome_store_clock import BootState

type ActionName = typ.Literal[
    "archived",
    "reconciled",
    "re-archived",
    "trimmed",
    "deleted",
    "repaired",
    "quarantined",
]

type Operation = typ.Literal["archive", "retain"]
"""The maintenance operation one command performs.

``archive`` compresses sealed sources and then applies retention; ``retain``
applies the same retention policy without archiving sealed sources, rewriting a
straddler in place instead. An existing archive is recompressed either way.
Both share the policy, lock, floor and report vocabulary, so a timer can run
either without learning a second set of rules.
"""

__all__ = [
    "ActionName",
    "ActionResult",
    "ArchiveContext",
    "Operation",
    "ignore_retry",
]


def _required_token() -> str:
    """Refuse a context built without a quarantine-token source.

    Raises
    ------
    TypeError
        Always, so no default source is bound inside this value module.
    """
    msg = "ArchiveContext requires a quarantine_token source"
    raise TypeError(msg)


@dc.dataclass(frozen=True, slots=True)
class ArchiveContext:
    """The layout, policy, moment and services one archive run works with.

    Attributes
    ----------
    layout : SegmentLayout
        The store's segment layout.
    policy : RetentionPolicy
        The effective retention and headroom policy.
    preset : int
        The XZ preset used for new and rewritten archives.
    now : datetime
        The run's caller-supplied UTC wall time.
    operation : Operation
        Which maintenance operation this run performs. A retention-only run
        never compresses a sealed source.
    clock_skew : bool
        Whether this run's clock reading was judged to have jumped. A locked
        run withholds age eviction for its own plan; an inspection reports the
        decision without changing its plan.
    suppress_age : bool
        Whether the age bound is withheld from this run's plans and their
        follow-up passes. This is the guard's effect, and it is separate from
        ``clock_skew`` so an inspection can report the decision without acting
        on it.
    clock_baseline_unreadable : bool
        Whether the persisted baseline could not be read.
    clock_boot_state : BootState
        How this firing's boot-clock sources answered; a source that is
        unavailable or unreadable applies no guard.
    clock_comparison : ClockComparison
        Whether the baseline and this reading could be compared at all.
        Whether the persisted clock baseline could not be read for an
        environmental reason. The guard applies no comparison, and the report
        names the fault rather than presenting the baseline as absent.
    clock : Callable[[], datetime]
        The UTC clock read for the report's finish time, so a test can pin
        the whole report instead of only its start.
    quarantine_token : Callable[[], str]
        The source of the random tag in a quarantine file's name.
    on_retry : Callable[[str, int, str], None]
        Receives the operation, attempt number and closed category of every
        reading the run retries, so a caller can report a store that keeps
        moving; the default discards them.
    """

    layout: SegmentLayout
    policy: RetentionPolicy
    preset: int
    now: dt.datetime
    operation: Operation = "archive"
    clock_decision: ClockDecision = ClockDecision()
    clock: cabc.Callable[[], dt.datetime] = utc_now
    quarantine_token: cabc.Callable[[], str] = _required_token
    on_retry: cabc.Callable[[str, int, str], None] = ignore_retry

    @property
    def compresses(self) -> bool:
        """Whether this operation may publish XZ archives.

        Returns
        -------
        bool
            True for an archive firing, False for a retention-only firing.
        """
        return self.operation == "archive"

    @property
    def trims_sealed(self) -> bool:
        """Whether this operation rewrites sealed sources in place.

        Returns
        -------
        bool
            True for a retention-only firing, False for an archive firing.
        """
        return self.operation == "retain"


@dc.dataclass(frozen=True, slots=True)
class ActionResult:
    """What one segment operation did, for the run report.

    Attributes
    ----------
    action : ActionName
        The closed operation name.
    sequence : int
        The segment sequence.
    logical_bytes : int
        Logical bytes the operation produced; zero for a deletion.
    physical_bytes : int
        Bytes the archive occupies after the operation.
    reason : str | None
        A closed reason for the operation. A quarantine names the fault; a
        deletion or trim names every bound that caused it, from ``age``,
        ``bytes`` and ``records``, joined by ``_and_`` when a single rewrite
        serves more than one.
    """

    action: ActionName
    sequence: int
    logical_bytes: int = 0
    physical_bytes: int = 0
    reason: str | None = None
