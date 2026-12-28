"""Feed OS events to Admission on one selector thread; pool reads use another."""

import contextlib
import dataclasses
import selectors
import time
import typing as typ

from buildlimits import (
    cache_backends,
    cgroups,
    config,
    config_priority,
    effect_dispatch,
    group_recovery,
    startup,
    status,
    supervisor_accept,
    supervisor_observability,
    supervisor_outcome_setup,
    supervisor_outcomes,
    supervisor_placement,
    supervisor_polling,
    supervisor_requests,
    supervisor_shutdown,
    supervisor_signals,
    supervisor_stop_report,
    supervisor_wiring,
)
from buildlimits.admission import Admission
from buildlimits.drain_loop import MAX_INTERNAL_FAILURES as MAX_INTERNAL_FAILURES
from buildlimits.drain_loop import DrainLoop, LoopEffects
from buildlimits.groups import Groups
from buildlimits.journal import log
from buildlimits.journal_policy import RoutineLineWriter
from buildlimits.journal_priority import Priority
from buildlimits.metrics import Metrics, MetricsPort, gauge_fields
from buildlimits.pool import PoolFailure, Token, TokenPool
from buildlimits.requesters import RequestObservation, Requests, listen
from buildlimits.service_readiness import notify_ready
from buildlimits.systemd import UserManager
from buildlimits.timing import Clock, as_clock

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import socket
    from pathlib import PurePosixPath

    from buildlimits.admission import Effect
    from buildlimits.cache_backend import CacheBackend
    from buildlimits.tracing import JournalTracer
TICK_SECONDS = 0.1


@dataclasses.dataclass(frozen=True, slots=True)
class SupervisorTelemetry:
    """Observation ports shared by one supervisor instance.

    Attributes
    ----------
    metrics : MetricsPort | None
        Event metrics; absent selects the no-op-safe default transport.
    tracer : JournalTracer | None
        Operation spans; absent disables tracing for embedded use and tests.
    routine_lines : RoutineLineWriter | None
        The journal writer, holding the resolved routine-line setting and the
        stream it governs; absent writes no routine line. The service entry
        point resolves it from the start-up environment and passes it here, so
        nothing below it consults the environment.
    """

    metrics: MetricsPort | None = None
    tracer: JournalTracer | None = None
    routine_lines: RoutineLineWriter | None = None


class Supervisor:
    """The running supervisor.

    Parameters
    ----------
    settings : config.SupervisorConfig
        The validated configuration.
    manager : UserManager
        The user manager port.
    clock : Callable[[], float] | Clock
        Monotonic time; a Clock also supplies control-fault retry sleep.
    telemetry : SupervisorTelemetry | None
        Failure-isolated metrics, operation spans and the journal's
        routine-line setting; defaults to no tracing and no routine lines.
    """

    def __init__(
        self,
        settings: config.SupervisorConfig,
        manager: UserManager | None = None,
        clock: cabc.Callable[[], float] | Clock = time.monotonic,
        *,
        telemetry: SupervisorTelemetry | None = None,
    ) -> None:
        """Assemble the supervisor; :meth:`start` does the work of starting."""
        self.settings = settings
        self.manager = manager or UserManager()
        self.timing = as_clock(clock)
        self.clock = self.timing.now
        observations = telemetry if telemetry is not None else SupervisorTelemetry()
        self.metrics = (
            observations.metrics if observations.metrics is not None else Metrics()
        )
        self.tracer = observations.tracer
        self.routine_lines = (
            observations.routine_lines
            if observations.routine_lines is not None
            else RoutineLineWriter()
        )

        built = cache_backends.select(settings, self.manager)
        # Composition sites ask this object for argv, environment and capability.
        self.backend: CacheBackend = built.composition
        self.admission = Admission(
            cache_detached=not self.backend.in_scope_work,
            capacity=settings.slots,
            priority=config_priority.priority_for(settings),
        )
        self.selector = selectors.DefaultSelector()
        self.requests = Requests(
            self.selector,
            self.clock,
            observation=RequestObservation(
                metrics=self.metrics, lines=self.routine_lines
            ),
        )
        self.groups = Groups(
            settings, self.manager, self.selector, self.clock, self.backend
        )
        wiring = self._cache_wiring(built)
        self.server, self.recovery = supervisor_wiring.watch_and_recovery(wiring)
        self.pool: TokenPool | None = None
        self.listener: socket.socket | None = None
        self.exit_status: int | None = None
        self.stop_watch = supervisor_stop_report.new_watch(settings)
        self._stopping = False
        self._stop_requested = False
        self._graceful_stop_requested = False
        self._signals_read = self._signals_write = -1
        self._signals_previous: tuple[int, object] = (-1, None)  # restored on close
        self.loop = DrainLoop(
            sleep=self.timing.sleep,
            failure_observer=lambda failures: self._metric(
                "internal_error", failures=failures
            ),
        )
        self.health_reason: str | None = None
        self.outcomes: supervisor_outcome_setup.OutcomeShellPort = (
            supervisor_outcomes.NullOutcomeShell()
        )
        self._next_server_poll = self._next_health_poll = self._next_cache_poll = 0.0
        observers = supervisor_observability.configure(self)
        self.pressure = observers.pressure
        self.gauges = observers.gauges
        self._effect_handlers = effect_dispatch.effect_handlers(self)

    def _cache_wiring(self, built: cache_backends.Backends) -> supervisor_wiring.Wiring:
        """Share the selected backend pair between the watch and recovery.

        Returns
        -------
        supervisor_wiring.Wiring
            The existing supervisor ports and both adapters from one selection.

        Examples
        --------
        ``self._cache_wiring(built).server`` is ``built.managed``, so recovery
        always drives the very server the watch probes.
        """
        return supervisor_wiring.Wiring(
            self.settings,
            self.manager,
            self.clock,
            self.admission,
            self.metrics,
            built.managed,
            built.composition,
        )

    def start(self, own_cgroup: PurePosixPath) -> None:
        """Pass the restart barrier, open the pool and start listening.

        Parameters
        ----------
        own_cgroup : PurePosixPath
            The supervisor's own control-group path.
        """
        root = startup.user_manager_root(own_cgroup)
        slice_dir = cgroups.directory(
            startup.slice_path(root, self.settings.compilers_slice)
        )
        survivors = startup.drain_slice(slice_dir, self.settings.drain_timeout_seconds)
        log(f"restart barrier passed; terminated {survivors} surviving scope(s)")
        self.groups.slice_dir = slice_dir
        self.server.quiesce_live_cache(self.recovery.barrier, self.timing)
        self.server.drain_orphans()
        self.recovery.reclaim_after_accounting()
        self.pool = TokenPool(self.settings.device)
        self.selector.register(self.pool.wake_fd, selectors.EVENT_READ, "pool")
        self.listener = listen(self.settings.socket_path)
        self.selector.register(self.listener, selectors.EVENT_READ, "listener")
        self._watch_signals()
        self.server.refresh_cache_mode()
        self.outcomes, self.groups.labels = supervisor_outcomes.build_shell(self)
        supervisor_outcomes.start_labels(self)
        # Only a backend that owns a detached service may run a recovery.
        if not self.backend.in_scope_work:
            self.requests.recovery = lambda: self.recovery.request(
                "manual", self.clock()
            )
        self.requests.descriptors.configure(slots=self.settings.slots)
        log(
            f"admitting up to {self.settings.slots} compiler group(s) from "
            f"{self.settings.device}; cache mode {self.settings.cache_mode}"
        )
        notify_ready()
        self._metric("supervisor_started", health="healthy")

    @property
    def _failures(self) -> int:
        """Count loop faults without authorizing an early token-pool close."""
        return self.loop.failures

    def serve(self) -> int:
        """Drain existing work before allowing the supervisor process to exit.

        Returns
        -------
        int
            Non-zero after unhealthy recovery; zero after orderly shutdown.
        """
        effects = LoopEffects(
            self._dispatch, self._tick, self._unhealthy, lambda: self.exit_status
        )
        result = self.loop.run(self.selector, effects, tick_seconds=TICK_SECONDS)
        supervisor_shutdown.settle_token_request(self)
        self.requests.close_all()
        self.outcomes.close(1.0)
        return result

    def _dispatch(self, tag: object) -> None:
        """Route one ready descriptor to its handler."""
        supervisor_shutdown.honour_stop_request(self)
        match tag:
            case "listener":
                self._accept()
            case "pool":
                self._pool_events()
            case ("conn", int() as request_id):
                self._connection_ready(request_id)
            case ("errors", str() as group_id):
                self._exec_outcome(group_id)
            case supervisor_signals.SIGNALS_TAG:
                self._reap_leaders()

    def _accept(self) -> None:
        """Bind the current listener and dispatch the resulting effects."""
        listener = self.listener
        if listener is None:
            return
        effects = supervisor_accept.accept(
            lambda: self.requests.accept(listener, self.status),
            lambda number: self.pressure.pause(
                listener, number, self.requests.descriptors, self.requests.retained
            ),
            self.admission,
        )
        self._apply(effects)

    def _failed_replies(self) -> None:
        """Cancel disconnected requesters before any queued child can launch."""
        while self.requests.failed_replies:
            effects = supervisor_requests.cancel_failed(self.requests, self.admission)
            self._apply(effects)

    def _connection_ready(self, request_id: int) -> None:
        """Cancel a request whose requester has gone away."""
        if self.requests.disconnected(request_id) is not None:
            self._cancel_pending(request_id)

    def _cancel_pending(self, request_id: int) -> None:
        """Cancel admission before forgetting an ungrouped recorded requester."""
        entry = self.requests.pending.get(request_id)
        if entry is None:
            return
        self._apply(self.admission.cancel(request_id))
        if entry.group_id is None:
            self.requests.cancel_queued(request_id)

    def _pool_events(self) -> None:
        """Feed tokens and pool failures into admission."""
        self._failed_replies()
        events = () if self.pool is None else self.pool.events()
        for event in events:
            match event:
                case Token(value=value):
                    self._apply(self.admission.token_arrived(value))
                case PoolFailure(reason=reason):
                    self._metric("pool_failure", operation="read")
                    self._unhealthy(reason)

    def _watch_signals(self) -> None:
        """Wake the event loop on SIGCHLD through a self-pipe."""
        supervisor_signals.watch_signals(self)

    _reap_leaders = supervisor_signals.reap_leaders
    _exec_outcome = supervisor_placement.exec_outcome

    def _launch(self, request_id: int, group_id: str, *, cached: bool) -> None:
        """Delegate scope placement to its focused workflow module."""
        supervisor_placement.launch(self, request_id, group_id, cached=cached)

    request_stop = supervisor_shutdown.request_stop
    request_graceful_stop = supervisor_shutdown.request_graceful_stop
    stop = supervisor_shutdown.stop
    _shutdown = supervisor_shutdown.shutdown
    close = supervisor_shutdown.close

    def _tick(self) -> None:
        """Advance draining groups, escalations and periodic checks."""
        try:
            supervisor_shutdown.honour_stop_request(self)
            supervisor_shutdown.settle_graceful_stop(self)
            self.pressure.resume(self.listener)
            self._failed_replies()
            if self._signals_read >= 0:
                self._reap_leaders()
            self.requests.prune_completed(self.admission.groups)
            group_recovery.retry_termination(self.groups, self.admission)
            group_recovery.empty_groups(self)
            now = self.clock()
            supervisor_polling.poll_services(self, now)
            supervisor_observability.sample(self, now)
            supervisor_observability.publish_due(self, now)
            if not self.admission.healthy and not self.admission.groups:
                self._shutdown()
        finally:
            # Keep reports active during drain faults and isolate their unwind.
            if self.exit_status is None and self.stop_watch.started_at is not None:
                report_sinks = supervisor_stop_report.ReportSinks(log, self._metric)
                supervisor_stop_report.report_due(self, report_sinks)

    def _unhealthy(self, reason: str) -> None:
        """Stop admitting and drain everything after a pool failure."""
        self.health_reason = self.health_reason or reason
        if not self.admission.healthy:
            return
        effect_dispatch.mark_health_cancellations(self)
        effects = self.admission.health_failed()
        with contextlib.suppress(OSError):
            log(f"unhealthy: {reason}; draining before exit", priority=Priority.WARNING)
        self._metric("health_changed", health="unhealthy")
        self._apply(effects)

    def _apply(self, effects: list[Effect]) -> None:
        """Carry out admission effects in order."""
        if effects:
            # Admission already applied the transition and ``Launch`` blocks
            # in the scope call, so fold the new depth before the handlers run.
            now = self.clock()
            supervisor_observability.sample(self, now)
            supervisor_observability.publish_due(self, now)
        for effect in effects:
            self._effect_handlers[type(effect)](effect)

    def _request_token(self) -> None:
        """Ask the pool's reader thread for a token."""
        if self.pool is not None:
            self.pool.request()

    def _return_token(self, token: bytes) -> None:
        """Write a token back, treating failure as loss of pool health."""
        if self.pool is None:
            return
        try:
            self.pool.give_back(token)
        except OSError as error:
            self._metric("pool_failure", operation="return")
            self._unhealthy(f"returning a token failed: {error}")

    def _metric(self, event: str, **fields: object) -> None:
        """Attach the current gauge snapshot to one dispatch observation."""
        self.metrics.emit(event, **gauge_fields(self.admission.counts()), **fields)

    def status(self) -> dict[str, object]:
        """Describe the supervisor's current state.

        Returns
        -------
        dict[str, object]
            A JSON-compatible status document; see :func:`status.describe`.
        """
        return status.describe(self)
