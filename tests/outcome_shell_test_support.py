"""Small deterministic ports for supervisor outcome-shell tests."""

import dataclasses as dc
import datetime as dt
import typing as typ
from types import SimpleNamespace

from buildlimits.admission import Admission, CachePermission, Launch
from buildlimits.journal_success import Summaries
from buildlimits.metrics import Metrics
from buildlimits.outcome_archive_history import ActiveHistory
from buildlimits.outcome_attribution import Generation
from buildlimits.outcome_key import Salt
from buildlimits.outcome_ports import Pending, StatisticsText, StoreResult, Ticket
from buildlimits.outcome_retention import (
    DEFAULT_HEADROOM_BYTES,
    DEFAULT_MAX_AGE_DAYS,
    LEGACY_MAX_BYTES,
)
from buildlimits.request_labels import NO_LABELS
from buildlimits.supervisor_outcome_setup import NullOutcomeShell, OutcomeShellPort
from buildlimits.supervisor_outcomes import OutcomeDependencies, OutcomeShell

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.config import SupervisorConfig
    from buildlimits.nonblocking_child import ChildReaper
    from buildlimits.outcome_ports import (
        OutcomeStorePort,
        ServerProcessPort,
        StatisticsPort,
    )
    from buildlimits.outcome_record_format import StoreRecord
    from buildlimits.supervisor import Supervisor
    from buildlimits.tracing import JournalTracer


class RecordingMetrics(Metrics):
    """Retain submitted event values while preserving schema validation."""

    def __init__(self) -> None:
        """Start an empty bounded observation list."""
        super().__init__()
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, **fields: object) -> bool:
        """Record an event for assertions, then use the real schema boundary.

        Returns
        -------
        bool
            Whether the schema boundary accepted the record.
        """
        self.events.append((event, fields))
        return super().emit(event, **fields)


class PendingStatistics:
    """Return a stable query ticket whose poll remains pending."""

    def __init__(self, poll_result: Pending | StatisticsText | None = None) -> None:
        """Create call records for a pending or immediate query result."""
        self.starts: list[float] = []
        self.polls: list[float] = []
        self.issued: list[Ticket] = []
        self.closed: list[Ticket] = []
        self.poll_result = Pending() if poll_result is None else poll_result

    def start(self, now: float) -> Ticket:
        """Start one pending query with a two-second deadline.

        Returns
        -------
        Ticket
            The opaque ticket that remains pending until its deadline.
        """
        self.starts.append(now)
        ticket = Ticket(len(self.starts), now + 2.0)
        self.issued.append(ticket)
        return ticket

    def poll(self, ticket: Ticket, now: float) -> Pending | StatisticsText:
        """Keep the scripted ticket outstanding without waiting.

        Returns
        -------
        Pending | StatisticsText
            The configured pending state or immediate statistics document.
        """
        del ticket
        self.polls.append(now)
        return self.poll_result

    def close(self, ticket: Ticket) -> None:
        """Record cancellation of an outstanding query.

        Raises
        ------
        AssertionError
            If the ticket was not issued by this statistics port.
        """
        if ticket not in self.issued:
            raise AssertionError
        self.closed.append(ticket)


class FakeServerProcess:
    """Supply one stable identity for generation-bound recorder tests."""

    @staticmethod
    def generation() -> Generation:
        """Return a fixed server identity.

        Returns
        -------
        Generation
            One stable test server identity.
        """
        return Generation("invocation", 123, 456)

    @staticmethod
    def full_emit_metadata() -> frozenset[str]:
        """Return no child metadata in query-only recorder tests.

        Returns
        -------
        frozenset[str]
            No fake compiler metadata.
        """
        return frozenset()


class FakeWriter:
    """Accept records and expose deterministic startup and close results."""

    def __init__(self) -> None:
        """Create empty store call records."""
        self.records: list[StoreRecord] = []
        self.closed: list[float] = []
        self.is_closed = False

    @staticmethod
    def salt_result() -> Salt:
        """Return test-only stable key material immediately.

        Returns
        -------
        Salt
            Fixed local-only key material for the recorder tests.
        """
        return Salt(b"s" * 32, "test-salt")

    @staticmethod
    def take_results() -> tuple[StoreResult, ...]:
        """Return no asynchronous store work by default.

        Returns
        -------
        tuple[StoreResult, ...]
            An empty result collection.
        """
        return ()

    @staticmethod
    def retention() -> ActiveHistory:
        """Return an empty active snapshot for retention status tests.

        Returns
        -------
        ActiveHistory
            A complete snapshot with no retained rows.
        """
        return ActiveHistory()

    def append(self, record: StoreRecord) -> None:
        """Retain an immutable record for the surrounding test.

        Raises
        ------
        AssertionError
            If an append is attempted after shutdown.
        """
        if self.is_closed:
            raise AssertionError
        self.records.append(record)

    def close(self, timeout: float) -> bool:
        """Record the caller's bounded shutdown allowance.

        Returns
        -------
        bool
            Always ``True``: the fake stops at once.

        Raises
        ------
        AssertionError
            If the shutdown timeout is negative.
        """
        if timeout < 0:
            raise AssertionError
        self.closed.append(timeout)
        self.is_closed = True
        return True


@dc.dataclass(slots=True)
class OutcomeWorld:
    """Bundle the shell, its actual admission machine and observation fakes."""

    shell: OutcomeShellPort
    admission: Admission
    metrics: RecordingMetrics
    statistics: PendingStatistics
    writer: FakeWriter
    supervisor: SimpleNamespace


@dc.dataclass(frozen=True, slots=True)
class OutcomeWorldOptions:
    """Optional injected ports and quiet-point settings for shell tests.

    ``wall_clock`` supplies the shell's wall-clock reading, so a test can prove
    which moment a label and its admission evidence carry.

    ``server_port`` and ``statistics_port`` replace the fakes with real ports,
    so the opt-in host check drives the shell itself rather than the recorder
    beneath it; ``supervisor_generation`` fixes the clock domain.
    ``real_writer`` leaves the store writer to the shell, so the bytes under
    test come from its own asynchronous append path. ``warn`` takes the
    shell's shutdown warnings.
    """

    recovery_marker: Path | None = None
    recording: bool = True
    statistics_port: StatisticsPort | None = None
    server_port: ServerProcessPort | None = None
    supervisor_generation: str | None = None
    real_writer: bool = False
    reaper: ChildReaper | None = None
    writer: OutcomeStorePort | None = None
    clock: cabc.Callable[[], float] | None = None
    wall_clock: cabc.Callable[[], dt.datetime] | None = None
    tracer: JournalTracer | None = None
    policy_settings: SupervisorConfig | None = None
    record_mode: str = "each"  # Shell tests assert each writer result.
    warn: cabc.Callable[[str], None] = lambda _line: None


_DEFAULT_OUTCOME_WORLD_OPTIONS = OutcomeWorldOptions()


def admitted_launch(
    admission: Admission, request_id: int, *, cacheable: bool = True
) -> Launch:
    """Queue one request and return the launch its first token admits.

    Example:
        launch = admitted_launch(world.admission, 7, cacheable=False)

    Returns
    -------
    Launch
        The launch admission dispatched for the queued request.

    Raises
    ------
    AssertionError
        If admission refuses the request or the token does not release it.
    """
    if not admission.submit(request_id, cacheable=cacheable):
        msg = "the supervisor must accept the queued request"
        raise AssertionError(msg)
    effects = admission.token_arrived(b"+", cache_permitted=CachePermission.PERMITTED)
    launch = next((effect for effect in effects if isinstance(effect, Launch)), None)
    if launch is None:
        msg = "the held token must admit the queued request"
        raise AssertionError(msg)
    return launch


def _policy_value(settings: SupervisorConfig | None, name: str, default: int) -> int:
    """Read one retention field from optional settings.

    Returns
    -------
    int
        The configured value, or the documented default when the caller
        supplied no settings.
    """
    return default if settings is None else int(getattr(settings, name))


def _world_settings(tmp_path: Path, options: OutcomeWorldOptions) -> SimpleNamespace:
    """Build the retention settings the fake supervisor exposes.

    Returns
    -------
    SimpleNamespace
        A complete policy beside the paths and mode the shell reads.
    """
    policy_settings = options.policy_settings
    return SimpleNamespace(
        sccache_socket=tmp_path / "sccache.sock",
        sccache_executable="sccache",
        recovery_marker=(
            tmp_path / "barrier"
            if options.recovery_marker is None
            else options.recovery_marker
        ),
        cache_outcomes="record" if options.recording else "off",
        cache_mode="sccache",
        journal_success_records=options.record_mode,
        # Status retention derives its limits from a complete policy.
        cache_outcomes_max_age_days=_policy_value(
            policy_settings, "cache_outcomes_max_age_days", DEFAULT_MAX_AGE_DAYS
        ),
        cache_outcomes_max_bytes=_policy_value(
            policy_settings, "cache_outcomes_max_bytes", LEGACY_MAX_BYTES
        ),
        cache_outcomes_max_records=_policy_value(
            policy_settings, "cache_outcomes_max_records", 0
        ),
        cache_outcomes_archive_headroom_bytes=_policy_value(
            policy_settings,
            "cache_outcomes_archive_headroom_bytes",
            DEFAULT_HEADROOM_BYTES,
        ),
    )


def make_outcome_world(
    tmp_path: Path,
    options: OutcomeWorldOptions = _DEFAULT_OUTCOME_WORLD_OPTIONS,
) -> OutcomeWorld:
    """Create a record-mode shell with an idle quiet point and fake ports.

    Example:
        world = make_outcome_world(tmp_path)
        world.shell.on_tick(0.0)

    Returns
    -------
    OutcomeWorld
        A shell and recording fakes with an idle quiet point.
    """
    admission = Admission(cached=True, capacity=2)
    metrics = RecordingMetrics()
    selected_statistics = (
        PendingStatistics()
        if options.statistics_port is None
        else options.statistics_port
    )
    writer = FakeWriter() if options.writer is None else options.writer
    shell_writer = None if options.real_writer else writer
    supervisor = SimpleNamespace(
        settings=_world_settings(tmp_path, options),
        metrics=metrics,
        tracer=options.tracer,
        clock=(lambda: 0.0) if options.clock is None else options.clock,
        admission=admission,
        server=SimpleNamespace(cache_allowed=lambda: True),
        recovery=SimpleNamespace(describe=lambda _now: {"phase": "idle"}),
        groups=SimpleNamespace(
            wall_clock=options.wall_clock or (lambda: dt.datetime.now(dt.UTC)),
            labels=NO_LABELS,
        ),
    )
    if options.recording:
        shell = OutcomeShell(
            typ.cast("Supervisor", supervisor),
            dependencies=OutcomeDependencies(
                environment={"HOME": str(tmp_path)},
                writer=shell_writer,
                statistics=selected_statistics,
                server=(
                    FakeServerProcess()
                    if options.server_port is None
                    else options.server_port
                ),
                reaper=options.reaper,
                warn=options.warn,
                policy=Summaries.from_setting(options.record_mode).policy,
                wall_clock=options.wall_clock,
                supervisor_generation=options.supervisor_generation,
            ),
        )
    else:
        shell = NullOutcomeShell()
    return OutcomeWorld(
        shell,
        admission,
        metrics,
        typ.cast("PendingStatistics", selected_statistics),
        typ.cast("FakeWriter", writer),
        supervisor,
    )
