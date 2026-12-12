"""The supervisor's view of the configured cache backend.

The supervisor asks three things of a detached cache: whether a crashed
predecessor left compilations running in it, what work it is visibly running
while server-drain tokens wait, and whether new groups can be composed with
it.
:class:`ServerWatch` answers them through the detached adapter --
:class:`buildlimits.cache_backend.DetachedCacheBackend`, the lifecycle sccache
is the only backend to implement today -- and turns a cache whose state cannot
be read into the safe decision for each question: start-up fails, the tokens
stay held, and new groups compile directly.

A cache that keeps its work inside the compiler's scope has no detached work
to account for, so nothing waits and nothing is drained. Only one question is
left, whether new groups can be composed with it, and that is asked of
whichever backend the mode selected.

``server`` is therefore the detached adapter and is touched only under
:func:`buildlimits.cache_modes.is_detached_mode`, while ``backend`` is the
health port every cache mode has.
"""

import dataclasses as dc
import time
import typing as typ

from buildlimits import cache_quiesce, server_drain
from buildlimits.cache_backend import CacheBackend, CacheError, DirectCache
from buildlimits.cache_modes import (
    is_cache,
    is_detached_mode,
    mode_name,
    mode_unavailable,
)
from buildlimits.drain_metrics import DrainMetrics
from buildlimits.drain_ports import DrainCommandPorts
from buildlimits.journal import Journal, log
from buildlimits.journal_priority import Priority
from buildlimits.metrics import Metrics, gauge_fields
from buildlimits.recovery_starvation import RetainedDrainAge
from buildlimits.sccache import StartupAccountingError

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission import Admission, Effect
    from buildlimits.cache_backend import DetachedCacheBackend
    from buildlimits.drain_guidance import FaultKind
    from buildlimits.drain_ports import JournalPort
    from buildlimits.metrics import MetricsPort
    from buildlimits.recovery_barrier import RecoveryBarrier
    from buildlimits.timing import Clock

#: Consecutive unreachable polls required before new groups stop composing
#: with a *detached* cache. One slow ``daemon status`` under load reads as a
#: timeout, so a single reading is not evidence of a stopped daemon: the
#: deadline-based hold in :meth:`ServerWatch.hold_cache` already handles the
#: stop-and-restart window, and this counter absorbs the transient that is not
#: a deadline. Two is the smallest number that distinguishes "answered slowly
#: once" from "consistently not answering", and it still falls back within two
#: five-second poll intervals of a server that really has stopped.
#:
#: The allowance is deliberately *not* extended to an in-scope backend. There
#: the supervisor owns no service, so composing against a dead daemon does not
#: cost a fallback notice -- the client takes its own start branch and creates a
#: daemon inside the admitted scope, where it outlives the wrapper that started
#: it. That is measured, not presumed: kache 2.0.0-rc.1 does it even with
#: ``KACHE_LOCAL_ONLY=1`` set, which only restricts the daemon it starts rather
#: than preventing the start. So for an in-scope cache a single unreachable
#: reading settles at once; the window this allowance would open is precisely
#: the one the health probe exists to close.
UNREACHABLE_POLLS_BEFORE_DIRECT = 2


@dc.dataclass(slots=True)
class ServerWatch:
    """Probe the managed server on the supervisor's behalf.

    Parameters
    ----------
    server : DetachedCacheBackend
        The managed server. Only a detached mode touches it.
    admission : Admission
        The admission state whose cache mode and server-drain tokens the
        server's state decides.
    cache_mode : str
        The configured cache mode. Only a detached mode needs the drain
        questions answered; every cache mode asks whether it can compose.
    backend : CacheBackend
        The health port of the backend the mode selected. It is read for
        composition permission in every cache mode, including the in-scope
        ones that have no managed server.
    metrics : MetricsPort
        Failure-isolated port for cache and server-drain transitions.
    clock : Callable[[], float]
        Monotonic clock bounding drain-query retries.
    automatic_recovery_pending : Callable[[], bool]
        Reports whether the supervisor's own recovery is due or under way, so a
        live-work fault is not presented as needing an operator while it is.
    drain_age : RetainedDrainAge
        The recovery machine's retained-drain age, shared so a partial release
        restarts the same clock the trigger reads.
    drain_metrics : DrainMetrics
        Shared operation observer; never changes cache-accounting authority.
    journal : JournalPort
        Diagnostic sink the drain command writes through.
    """

    server: DetachedCacheBackend
    admission: Admission
    cache_mode: str
    backend: CacheBackend = dc.field(default_factory=DirectCache)
    metrics: MetricsPort = dc.field(default_factory=Metrics)
    _fault: str | None = None
    _reachable: bool | None = None
    _unreachable_polls: int = 0
    clock: cabc.Callable[[], float] = time.monotonic
    drain: server_drain.DrainState = dc.field(default_factory=server_drain.DrainState)
    automatic_recovery_pending: cabc.Callable[[], bool] = lambda: False
    drain_age: RetainedDrainAge = dc.field(default_factory=RetainedDrainAge)
    drain_metrics: DrainMetrics = dc.field(default_factory=DrainMetrics)
    journal: JournalPort = dc.field(default_factory=Journal)
    _cache_hold_until: float = 0.0

    @property
    def drain_fault(self) -> str | None:
        """The latest drain retention or failure reason."""
        return self.drain.fault

    @property
    def drain_fault_kind(self) -> FaultKind | None:
        """The latest drain fault classification."""
        return self.drain.kind

    @property
    def drain_attempts(self) -> int:
        """The number of consecutive failed drain checks."""
        return self.drain.attempts

    def hold_cache(self, seconds: float) -> None:
        """Deny cache composition for a bounded interval from now.

        This is a denial deadline, never evidence: it cannot release a token,
        ``accounted_drain`` remains the sole authority for a server-drain
        token, and every other reading comes from a real probe. It buys the
        interval between asking the cache to stop and observing it back in
        service, in which a reachability reading would be stale.

        Parameters
        ----------
        seconds : float
            How long composition stays denied. Repeated calls move the only
            deadline, bounded by the caller, so a hold cannot be renewed into
            perpetuity by the machine that is supposed to expose its own
            failure.
        """
        self._cache_hold_until = max(self._cache_hold_until, self.clock() + seconds)

    def release_cache(self) -> None:
        """End the recovery denial and re-decide composition on a fresh reading.

        Only the recovery transaction calls this, and only once its restart has
        been issued. The restart is a queued job rather than an awaited one, so
        issuing it is no evidence that the server is back: the hold is retired
        and immediately replaced by a real reachability probe. A server that is
        still coming up reads as unreachable, and composition stays denied
        until the loop's own cache poll observes it answering. Taking the
        reading here rather than deferring it is what closes that window: the
        poll cadence is seconds wide, and the whole stop-and-restart can
        complete inside one interval.

        This reading is deliberately taken *without* the consecutive-failure
        allowance :meth:`refresh_cache_mode` applies to the periodic poll. That
        allowance exists to absorb a lone slow probe, which is a claim about a
        server nobody asked to do anything. This reading follows a restart the
        transaction has just issued, so an unreachable answer here is evidence
        the server has not come back rather than noise: composing on the stale
        reading would hand out a cached group inside the window the hold was
        taken to close.
        """
        self._cache_hold_until = 0.0
        self.refresh_cache_mode(_allow_transient_failure=False)

    def cache_allowed(self) -> bool:
        """Report whether cache composition is permitted right now.

        Only a recovery transaction takes a hold, and only a detached backend
        has one to recover, so the deadline answers for every mode: it is never
        moved in a mode that has no transaction. What differs is the mode gate,
        which asks whether a cache was configured at all rather than whether it
        is detached -- an in-scope cache composes while its health holds.

        Returns
        -------
        bool
            Whether the configuration names a cache and no recovery hold is
            outstanding.
        """
        return is_cache(self.cache_mode) and self.clock() >= self._cache_hold_until

    def quiesce_live_cache(self, barrier: RecoveryBarrier, timing: Clock) -> None:
        """Stop a live cache under the barrier so that start-up can account for it.

        Parameters
        ----------
        barrier : RecoveryBarrier
            The restart barrier the managed unit's condition reads.
        timing : Clock
            Monotonic time and sleep for the bounded wait.

        Raises
        ------
        StartupAccountingError
            If the live cache cannot be stopped and verified; see
            :func:`buildlimits.cache_quiesce.quiesce_live_cache`.
        """  # ruff: ignore[docstring-extraneous-exception] - cache_quiesce raises it.
        if is_detached_mode(self.cache_mode):
            cache_quiesce.quiesce_and_report(
                self.server, barrier, timing, self._report_quiesce
            )

    def _report_quiesce(self, outcome: str, seconds: float) -> None:
        """Meter how a start-up stop of a live cache ended."""
        self.metrics.emit(
            "cache_quiesce", quiesce_outcome=outcome, quiesce_seconds=seconds
        )

    def drain_orphans(self) -> None:
        """Require accounted server work before the admission pool opens.

        Raises
        ------
        StartupAccountingError
            If an earlier server remains live or its stopped state cannot be
            verified. Coordinate a quiet server stop before restarting this
            supervisor; startup must not interrupt another build's work.
        """
        if not is_detached_mode(self.cache_mode):
            return
        try:
            self.server.accounted_drain()
        except CacheError as error:
            name = mode_name(self.cache_mode)
            msg = (
                f"startup cannot account for managed cache work: {error}; "
                f"operator action: coordinate a quiet {name} stop, verify its "
                "empty cgroup, then restart admission; "
                "do not interrupt active builds"
            )
            raise StartupAccountingError(msg) from error

    def release_drained_tokens(self) -> list[Effect]:
        """Apply one drain reading through the policy's narrow ports.

        This method only assembles the collaborators; the decision and every
        effect remain in :mod:`buildlimits.server_drain`.

        Returns
        -------
        list[Effect]
            The returns admission decides on, or nothing while no token waits
            or the reading cannot be trusted.
        """
        return server_drain.release_drained_tokens(
            self.drain,
            DrainCommandPorts(
                probe=self.server,
                ledger=self.admission,
                metrics=self.metrics,
                journal=self.journal,
                clock=self.clock,
                drain_age=self.drain_age,
                observer=self.drain_metrics,
                automatic_recovery_pending=self.automatic_recovery_pending,
                cache_name=mode_name(self.cache_mode),
            ),
        )

    def refresh_cache_mode(self, *, _allow_transient_failure: bool = True) -> None:
        """Compose new groups with the cache only while it can serve work.

        For a detached backend, one unreachable reading does not withdraw
        composition. The probe is bounded at half a second, so a server
        answering slowly under load reads as a timeout rather than as a
        stopped one: acting on a single result would clear ``admission.cached``,
        and every group composed before the next poll -- up to a five-second
        interval -- would compile directly with the fallback notice. A stopped
        or missing server fails every poll, so requiring
        ``UNREACHABLE_POLLS_BEFORE_DIRECT`` consecutive failures still falls
        back within two poll intervals while a lone slow answer is absorbed.

        An in-scope backend gets no such allowance and settles on its first
        reading. There the supervisor owns no service to fall back from:
        composing against a dead daemon lets the client start one inside the
        admitted scope, where it outlives the wrapper. kache 2.0.0-rc.1 is
        measured to do exactly that even with ``KACHE_LOCAL_ONLY=1``, so
        holding composition open for one extra poll would open the very window
        the probe exists to close. A reachable reading always restores
        composition at once, because coming back is never the unsafe direction.

        Parameters
        ----------
        _allow_transient_failure : bool
            Whether a lone unreachable reading may leave composition
            unchanged. :meth:`release_cache` passes ``False``, because its
            reading follows a restart the transaction has just issued and an
            unreachable answer there is the absence the hold was protecting
            against, not noise.
        """
        if not is_cache(self.cache_mode):
            self._unreachable_polls = 0
            self.admission.cached = False
            return
        try:
            reachable, fault = self.backend.is_reachable(), None
        except CacheError as error:
            reachable, fault = False, str(error)
        self._unreachable_polls = 0 if reachable else self._unreachable_polls + 1
        # A first failure keeps whatever composition was already permitted, so
        # a lone slow answer cannot withdraw it -- but only where composing
        # against a dead daemon is harmless, which is the case the supervisor
        # owns the service. There is also nothing to preserve when the cache was
        # not composing, so an unavailable cache settles on its first reading
        # rather than waiting for a second.
        may_outlive_scope = not self.backend.in_scope_work
        within_allowance = (
            _allow_transient_failure
            and may_outlive_scope
            and (self._unreachable_polls < UNREACHABLE_POLLS_BEFORE_DIRECT)
        )
        settled = reachable or (self.admission.cached and within_allowance)
        self._announce_reachability(reachable=settled, fault=fault)
        self._fault = fault
        self.admission.cached = settled

    def _announce_reachability(self, *, reachable: bool, fault: str | None) -> None:
        """Journal and meter a reachability reading, once per change."""
        if fault is not None:
            # A tolerated first failure leaves composition on, so the line says
            # which state holds; the withdrawal is written when it happens.
            if fault != self._fault or reachable != self.admission.cached:
                outcome = "still caching" if reachable else "compiling directly"
                log(f"{fault}; {outcome}", priority=Priority.WARNING)
        elif fault is None and reachable != self.admission.cached:
            log(
                _reachability_line(self.cache_mode, reachable=reachable),
                priority=Priority.NOTICE if reachable else Priority.WARNING,
            )
        if reachable != self._reachable:
            self.metrics.emit(
                "cache_reachability",
                **gauge_fields(self.admission.counts()),
                reachable=reachable,
            )
            self._reachable = reachable


def _reachability_line(cache_mode: str, *, reachable: bool) -> str:
    """Word a composition change for the configured backend.

    A detached backend is a service this supervisor owns, so the line says so.
    An in-scope backend is not, and calling it a managed server would send the
    operator looking for a unit that does not exist.

    Parameters
    ----------
    cache_mode : str
        The configured cache mode.
    reachable : bool
        The reading the line reports.

    Returns
    -------
    str
        The journal line.

    Examples
    --------
    >>> _reachability_line("sccache", reachable=True)
    'the managed sccache server is reachable; caching compilations'
    >>> _reachability_line("sccache", reachable=False)
    'the managed sccache server is unreachable; compiling directly'
    >>> _reachability_line("kache", reachable=False)
    'kache is unavailable; compiling directly'
    >>> _reachability_line("kache", reachable=True)
    'kache is caching compilations'
    """
    name = mode_name(cache_mode)
    # The detached wording keeps main's established "is reachable; caching
    # compilations" line, so an operator's journal and any probe that matches
    # on it are unchanged by the arrival of a second backend. Only an
    # in-scope backend, whose health is a daemon it does not own, gets the
    # shorter form.
    if is_detached_mode(cache_mode):
        if reachable:
            return f"the managed {name} server is reachable; caching compilations"
        return f"the managed {name} server is unreachable; compiling directly"
    if reachable:
        return f"{name} is caching compilations"
    return f"{name} is {mode_unavailable(cache_mode)}; compiling directly"
