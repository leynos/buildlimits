"""The bounded report shape and status vocabulary one archive run produces.

The report is the command's only user-facing surface: it names no filesystem
path and carries closed action and reason vocabularies. Rendering it and mapping
its status to an exit code are adapters' work, so the model stays a plain value.
The builders that classify an unfinished, dry, unsettled or unmeasurable run
live in ``outcome_archive_report_builders``.
"""

import dataclasses as dc
import typing as typ

from buildlimits.outcome_archive_context import ClockComparison, ignore_retry
from buildlimits.outcome_store_clock import (
    BootReading,
    BootState,
    system_boot_id,
    system_boottime,
)
from buildlimits.utc_text import utc_now

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt

    from buildlimits.metrics import MetricsPort
    from buildlimits.outcome_archive_context import ActionResult, Operation
    from buildlimits.outcome_archive_plan import PlanSummary
    from buildlimits.outcome_retention_report import RetainedHistory, RetentionLimits

type RunStatus = typ.Literal[
    "ok", "failed", "corrupt", "busy", "no_headroom", "unsettled"
]

__all__ = [
    "BUSY",
    "NO_HEADROOM",
    "UNREADABLE",
    "Maintenance",
    "RunOptions",
    "RunReport",
    "RunStatus",
    "Unfinished",
]


@dc.dataclass(frozen=True, slots=True)
class RunOptions:
    """The caller-selected settings for one run.

    Attributes
    ----------
    preset : int
        The XZ preset used for new and rewritten archives.
    operation : Operation
        Which maintenance operation to perform. ``retain`` applies the same
        retention policy without compressing sealed history.
    now : datetime | None
        The UTC wall time to use, or None to read the clock once.
    dry_run : bool
        Whether to plan without changing any file.
    clock : Callable[[], datetime]
        The clock for the run's start when ``now`` is None, and each finish.
    boot_id : Callable[[], BootReading[str]]
        The boot identifier source this firing's clock reading belongs to.
    boottime : Callable[[], BootReading[float]]
        The ``CLOCK_BOOTTIME`` source that follows suspended time.
    on_retry : Callable[[str, int, str], None]
        Receives each retried reading's operation, attempt and closed category.
    metrics : MetricsPort | None
        The transport an ``archive_run`` or ``retention_run`` record publishes
        through, or None.
    """

    preset: int = 6
    operation: Operation = "archive"
    now: dt.datetime | None = None
    dry_run: bool = False
    clock: cabc.Callable[[], dt.datetime] = utc_now
    boot_id: cabc.Callable[[], BootReading[str]] = system_boot_id
    boottime: cabc.Callable[[], BootReading[float]] = system_boottime
    on_retry: cabc.Callable[[str, int, str], None] = ignore_retry
    metrics: MetricsPort | None = None


@dc.dataclass(frozen=True, slots=True)
class Unfinished:
    """The closed classification of a run that could not start or complete.

    Attributes
    ----------
    status : RunStatus
        The status the report carries.
    reason : str
        The closed run-level reason.
    """

    status: RunStatus
    reason: str


BUSY = Unfinished("busy", "busy")
NO_HEADROOM = Unfinished("no_headroom", "no_headroom")
UNREADABLE = Unfinished("failed", "unreadable")


@dc.dataclass(frozen=True, slots=True)
class Maintenance:
    """The state a run left behind after its plan had executed.

    Attributes
    ----------
    state_written : bool
        Whether ``retention.json`` and the operation's report were installed.
    baseline_written : bool
        Whether this firing's clock baseline was recorded. A failure keeps the
        store intact but may withhold age eviction once more than necessary.
    markers_cleared : bool
        Whether the removal records this run needed to retire were retired. A
        failure leaves the records for the next firing but is reported, because
        a leftover marker could otherwise excuse a later loss. A run that did
        not attempt cleanup reports True.
    reason : str | None
        A closed reason when a document could not be persisted.
    """

    state_written: bool = True
    baseline_written: bool = True
    markers_cleared: bool = True
    reason: str | None = None

    def as_dict(self) -> dict[str, object]:
        """Return the stable JSON fields for maintenance state.

        Returns
        -------
        dict[str, object]
            Whether each document was persisted and why one was not.
        """
        return {
            "state_written": self.state_written,
            "baseline_written": self.baseline_written,
            "markers_cleared": self.markers_cleared,
            "reason": self.reason,
        }


@dc.dataclass(frozen=True, slots=True)
class RunReport:
    """The bounded outcome of one archive run or inspection.

    Attributes
    ----------
    status : RunStatus
        The closed run classification.
    operation : Operation
        Which maintenance operation produced this report.
    clock_skew : bool
        Whether this firing's clock reading was judged to have jumped. A
        locked run withheld age eviction for it; an inspection only reports the
        decision.
    clock_baseline_unreadable : bool
        Whether the persisted baseline could not be read.
    clock_boot_state : BootState
        How the firing's boot-clock sources answered. An unavailable or
        unreadable source applies no guard and is named here.
    clock_comparison : ClockComparison
        ``not_comparable`` when a recorded baseline or this reading lacks a
        boot identity or boot time, so the age guard did not run;
        ``no_baseline`` before a store has recorded one.
        Whether the persisted baseline could not be read for an environmental
        reason, so no comparison was possible.
    started_at : datetime
        When the run began.
    finished_at : datetime
        When the run finished.
    dry_run : bool
        Whether any file was changed.
    active_bytes : int
        Logical bytes in the writer's active file.
    retained_bytes : int
        Logical bytes retained after the run, or the bytes an inspection holds.
    fallback_bytes : int
        The part of ``retained_bytes`` taken from a physical file size when
        an archive's logical size is unknown; zero when all are measured.
    retained_records : int
        Records in the whole retained history: the closed rows sidecar metadata
        describes plus the rows in the active file. Entries without metadata
        contribute nothing; ``unmeasured_entries`` counts them instead.
    observed_from : datetime | None
        Earliest retained closed observation, when metadata describes one.
    observed_until : datetime | None
        Latest retained observation, from metadata or the active file.
    unmeasured_entries : int
        Effective entries whose record count and span could not be read: an
        archive with no trustworthy sidecar, or an undecodable active file.
    budget_bytes : int
        The configured logical byte budget.
    cutoff : datetime | None
        The age cutoff applied.
    plan : PlanSummary | None
        The plan this run executed or would execute.
    actions : tuple[ActionResult, ...]
        The operations performed.
    failures : tuple[tuple[int, str], ...]
        Sequences that could not be processed, with a closed reason.
    gaps : tuple[int, ...]
        Missing sequences at or above the retention floor.
    gaps_truncated : bool
        Whether more sequences are missing than ``gaps`` reports.
    missing_sidecars : tuple[int, ...]
        Archives with no sidecar.
    corrupt_sidecars : tuple[int, ...]
        Archives whose sidecar cannot be trusted.
    orphan_sidecars : tuple[int, ...]
        Sidecars with no archive.
    sealed_replacing : tuple[int, ...]
        Sealed sources whose in-place rewrite has not recorded its metadata.
    limits : RetentionLimits | None
        The effective retention bounds, or None when none was derived.
    retained : RetainedHistory | None
        What the store retains after the run, or after the inspected state.
    maintenance : Maintenance
        Whether the run persisted its state.
    reason : str | None
        A closed run-level reason when the run did not complete.
    """

    status: RunStatus
    started_at: dt.datetime
    finished_at: dt.datetime
    operation: Operation = "archive"
    clock_skew: bool = False
    clock_baseline_unreadable: bool = False
    clock_boot_state: BootState = "recorded"
    clock_comparison: ClockComparison = "compared"
    dry_run: bool = False
    active_bytes: int = 0
    retained_bytes: int = 0
    fallback_bytes: int = 0
    retained_records: int = 0
    observed_from: dt.datetime | None = None
    observed_until: dt.datetime | None = None
    unmeasured_entries: int = 0
    budget_bytes: int = 0
    cutoff: dt.datetime | None = None
    plan: PlanSummary | None = None
    actions: tuple[ActionResult, ...] = ()
    failures: tuple[tuple[int, str], ...] = ()
    gaps: tuple[int, ...] = ()
    gaps_truncated: bool = False
    missing_sidecars: tuple[int, ...] = ()
    corrupt_sidecars: tuple[int, ...] = ()
    orphan_sidecars: tuple[int, ...] = ()
    sealed_replacing: tuple[int, ...] = ()
    limits: RetentionLimits | None = None
    retained: RetainedHistory | None = None
    maintenance: Maintenance = dc.field(default_factory=Maintenance)
    reason: str | None = None
