"""Immutable events, commands and typestates for outcome recording."""

import dataclasses as dc
import typing as typ

from buildlimits.outcome_sightings import ChildSightings
from buildlimits.outcome_window import OutcomeWindow

if typ.TYPE_CHECKING:
    import datetime as dt

    from buildlimits.outcome_attribution import Generation, Reading
    from buildlimits.outcome_gate import QuietInputs
    from buildlimits.outcome_key import CacheKey
    from buildlimits.outcome_parser import ParserClass
    from buildlimits.outcome_ports import (
        GenerationFailure,
        Pending,
        QueryFailure,
        ReadFailure,
        SampleFailure,
        StatsReading,
        Ticket,
    )
    from buildlimits.outcome_record_format import ChildSighting, Origin, StoreRecord
    from buildlimits.outcome_request_label import RequestEvidence
    from buildlimits.outcome_vocabulary import (
        CacheResult,
        OutcomeReason,
        RecordOmission,
    )

type AttributionKind = typ.Literal["solo", "unanimous", "inferred", "request", "none"]


@dc.dataclass(frozen=True, slots=True)
class LaunchPayload:
    """Privacy-safe metadata retained for one cached launch.

    ``supervisor_generation`` names the supervisor process whose clock stamped
    the row. It is a bounded, opaque token that identifies a clock domain and
    an attempt namespace without revealing a host path or process identifier.

    ``is_request_labelled`` states that the launch was composed through the
    compiler shim, so its label comes from the evidence on its own ``Ended``
    event and it never enters the counter window (ADR 014 D5).
    """

    key: CacheKey | None
    origin: Origin
    parser_class: ParserClass
    metadata: str | None = None
    supervisor_generation: str | None = None
    is_request_labelled: bool = False


@dc.dataclass(frozen=True, slots=True)
class OutcomeEvent:
    """One journal-ready classification for a cached launch.

    ``record_omitted`` names whether this outcome was withheld before it reached
    the store: a closed reason when the launch had no key or no label moment, or
    ``none`` when a candidate row was built for it. ``none`` is not proof that a
    row reached the file. The event and its candidate row are built from the
    same launch in one transition, so the token describes that launch rather
    than a later guess, and the writer may still discard the row or leave it
    queued. What the reason does prove is that an outcome the writer's own
    discard counts could never see is counted by cause instead of vanishing.
    """

    cache_result: CacheResult
    outcome_attribution: AttributionKind
    crate_origin: Origin
    outcome_reason: OutcomeReason
    runtime_seconds: float
    window_groups: int
    child_sighting: ChildSighting = "unavailable"
    child_samples: int = 0
    record_omitted: RecordOmission = "none"


@dc.dataclass(frozen=True, slots=True)
class Launched:
    """A process group began, with key metadata only for cached launches.

    ``admitted_at`` is the wall-clock moment the supervisor admitted the
    group, captured where admission is decided. It is not derived from the
    later observation time, so a row that carries it can be predicted from
    before its outcome was known. ``observed_at`` is the launch's own
    wall-clock moment, retained as start evidence; a launch is not a label,
    so it never stamps a row's observation time.
    """

    group_id: str
    is_cached: bool
    payload: LaunchPayload
    now: float
    admitted_at: dt.datetime | None = None
    observed_at: dt.datetime | None = None


@dc.dataclass(frozen=True, slots=True)
class LaunchFailed:
    """A group failed before it could enter the cache outcome window."""

    group_id: str


@dc.dataclass(frozen=True, slots=True)
class Ended:
    """A group ended and its cache-window cleanliness became known.

    ``observed_at`` is the group's own completion moment. It is completion
    evidence only: a label cannot be known before the statistics reading that
    produces it completes, so this value never becomes a row's observation
    time. It is retained as the fallback for a purely synthetic event that
    carries no reading moment at all.

    ``evidence`` is the exit and shim report the shell verified for a
    request-labelled launch. It dates the label: the moment the ending is
    observed is when the label becomes known, so ``observed_at`` is the row's
    observation time for such a launch.
    """

    group_id: str
    is_clean: bool
    now: float
    observed_at: dt.datetime | None = None
    evidence: RequestEvidence | None = None


@dc.dataclass(frozen=True, slots=True)
class GateOpen:
    """A scheduler-approved read request with its current quiet-point inputs.

    ``observed_at`` is the wall-clock moment the gate was approved, carried
    alongside the monotonic time so a reading started from it has its own
    start evidence.
    """

    inputs: QuietInputs
    now: float
    observed_at: dt.datetime | None = None


@dc.dataclass(frozen=True, slots=True)
class PollResult:
    """One start or poll result from the statistics and generation ports.

    ``observed_at`` is the wall-clock moment the port returned this result.
    When the result is terminal it is the moment the reading's labels or
    refusals became known, and every row the reading emits shares it.

    ``after_generation_digest`` is the salted correlation key for the server
    generation the reading observed at its window's end. It is populated only
    from a successful generation read, and the reducer still withholds it from
    any window whose two boundaries do not name one server.
    """

    now: float
    result: Ticket | Pending | StatsReading | ReadFailure | QueryFailure
    before_generation: Generation | GenerationFailure | None = None
    after_generation: Generation | GenerationFailure | None = None
    observed_at: dt.datetime | None = None
    after_generation_digest: str | None = None


@dc.dataclass(frozen=True, slots=True)
class Stopping:
    """A graceful stop must close a ticket and account for every launch."""

    now: float
    observed_at: dt.datetime


@dc.dataclass(frozen=True, slots=True)
class Sampled:
    """One successful in-memory sample of full-emit child metadata."""

    metadata: frozenset[str]


@dc.dataclass(frozen=True, slots=True)
class SampleFailed:
    """One failed child sample, retained only as an aggregate reason."""

    failure: SampleFailure


type RecorderEvent = (
    Launched
    | LaunchFailed
    | Ended
    | GateOpen
    | PollResult
    | Stopping
    | Sampled
    | SampleFailed
)


@dc.dataclass(frozen=True, slots=True)
class StartQuery:
    """Command for the shell to start one bounded statistics read."""

    now: float


@dc.dataclass(frozen=True, slots=True)
class CloseQuery:
    """Command for the shell to close a terminal statistics ticket."""

    ticket: Ticket


@dc.dataclass(frozen=True, slots=True)
class QueryStarted:
    """Span transition emitted when a statistics query is requested."""

    now: float


@dc.dataclass(frozen=True, slots=True)
class QueryFinished:
    """Span transition emitted when a statistics query reaches a terminal result."""

    now: float
    reason: OutcomeReason


type RecorderCommand = StartQuery | CloseQuery
type SpanTransition = QueryStarted | QueryFinished


@dc.dataclass(frozen=True, slots=True)
class Outputs:
    """Effects returned by the reducer for its caller to publish or execute."""

    commands: tuple[RecorderCommand, ...] = ()
    events: tuple[OutcomeEvent, ...] = ()
    records: tuple[StoreRecord, ...] = ()
    spans: tuple[SpanTransition, ...] = ()
    reading_reasons: tuple[OutcomeReason, ...] = ()


@dc.dataclass(frozen=True, slots=True)
class _Launch:
    """One launch retained until a window closes or a refusal is emitted.

    ``completed_at`` is the launch's own completion moment, kept as evidence
    and used only as the documented fallback for a purely synthetic event.
    It is never the observation time of a label or refusal.
    """

    group_id: str
    payload: LaunchPayload
    started_at: float
    metadata: str | None = None
    sightings: ChildSightings = dc.field(default_factory=ChildSightings)
    runtime_seconds: float | None = None
    is_clean: bool = False
    completed_at: dt.datetime | None = None
    admitted_at: dt.datetime | None = None


@dc.dataclass(frozen=True, slots=True)
class Progress:
    """Shared counters, baseline, window and active launches across typestates."""

    baseline: Reading | None = None
    window: OutcomeWindow[_Launch] = dc.field(default_factory=OutcomeWindow)
    active: tuple[_Launch, ...] = ()
    next_read_at: float = 0.0
    failure_count: int = 0
    last_failure: OutcomeReason | None = None
    has_request_launches: bool = False


@dc.dataclass(frozen=True, slots=True)
class Idle:
    """Recorder is enabled and no statistics query is in flight."""

    progress: Progress = Progress()


@dc.dataclass(frozen=True, slots=True)
class Querying:
    """Recorder is waiting for one statistics query result."""

    progress: Progress
    started_at: float
    ticket: Ticket | None = None
    before_generation: Generation | GenerationFailure | None = None
    has_straddled_launch: bool = False


@dc.dataclass(frozen=True, slots=True)
class Disabled:
    """Recorder is terminal until the supervisor restarts."""

    progress: Progress


type RecorderState = Idle | Querying | Disabled
