"""Recover shared admission when detached cache work retains its tokens.

An interrupted cached compilation can leave accepted work inside the managed
sccache server after its compiler scope has emptied. Admission holds that
token while the server shows work no other cached group can own; attribution
returns it when that work ends, and this module is the fallback for work that
never ends or cannot be measured. It drives the intervention as bounded,
retried steps: write the restart barrier, stop the cache, wait for the
accounting, then clear the barrier and start the cache.

Only the two middle steps can fail, and neither releases a token. Time
authorizes one thing only: an automatic stop whose visible roots outlast
``RECOVERY_ROOTS_GRACE_SECONDS`` with nothing cached moving. A refused stop
retries for ever; accounting waits for the strict stopped-and-empty proof.
"""

import contextlib
import dataclasses as dc
import typing as typ

from buildlimits import (
    recovery_abandon,
    recovery_account,
    recovery_outlook,
    recovery_roots,
    recovery_starvation,
)
from buildlimits.journal import log
from buildlimits.metrics import Metrics, MetricsPort, gauge_fields
from buildlimits.recovery_guidance import report_deadline_stop, report_exhaustion
from buildlimits.recovery_reclaim import (
    new_barrier,
    reclaim_after_accounting,
    restart_fault,
)
from buildlimits.recovery_stop import request_stop as stop_cache
from buildlimits.systemd import SystemdError
from buildlimits.timing import seconds_since

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.admission_state import Counts
    from buildlimits.cache_backend import DetachedCacheBackend
    from buildlimits.recovery_barrier import RecoveryBarrier
    from buildlimits.recovery_starvation import StarvationReading

RECOVERY_RETRY_SECONDS = 30.0
RECOVERY_MAX_RETRY_SECONDS = 120.0
RECOVERY_FAILURE_LIMIT = 8

type Phase = typ.Literal["idle", "quiescing", "stopping", "accounting", "restarting"]


@dc.dataclass(slots=True)
class CacheRecovery:
    """Stop, account for, and restart the managed cache as one transaction.

    Parameters
    ----------
    policy : str
        ``manual`` acts only on operator request; ``starved`` also opens on
        starved cache work.
    cache : DetachedCacheBackend
        The managed server, whose control verbs queue jobs.
    marker : Path
        The restart barrier; the unit refuses to start while the file exists,
        so no cache returns before its work is accounted.
    counts : Callable[[], Counts]
        Reads the admission gauges; this machine never advances them.
    fault_kind : Callable[[], str | None]
        Classifies the drain probe's last fault; a manager fault never stops the cache.
    zero_visible_roots : Callable[[], bool]
        Whether the probe established zero visible roots; unproven answers
        False and releases no token.
    roots_are_visible : Callable[[], bool]
        Whether the probe established a visible root; unknown answers False,
        so it never starts the stop's grace.
    cache_mode : str
        Only ``sccache`` owns the barrier and server.
    metrics : MetricsPort
        Failure-isolated port for recovery transitions.
    hold_cache : Callable[[float], None]
        Denies composition for that many seconds, and nothing else, to close
        the window in which a token can arrive between stop and restart.
    release_cache : Callable[[], None]
        Ends the hold once the restart has been accepted, re-deciding
        composition on a fresh probe. A refused restart keeps it: a group
        composed with a server that did not come back is unaccounted.
    drain_age : RetainedDrainAge
        The retained-drain age shared with the server watch, so a partial
        release restarts the clock the trigger reads.
    """

    policy: str
    cache: DetachedCacheBackend
    marker: Path
    counts: cabc.Callable[[], Counts] = dc.field(kw_only=True)
    fault_kind: cabc.Callable[[], str | None] = dc.field(kw_only=True)
    zero_visible_roots: cabc.Callable[[], bool] = dc.field(
        default=lambda: False, kw_only=True
    )
    roots_are_visible: cabc.Callable[[], bool] = dc.field(
        default=lambda: False, kw_only=True
    )
    cache_mode: str = dc.field(default="sccache", kw_only=True)
    metrics: MetricsPort = dc.field(default_factory=Metrics, kw_only=True)
    hold_cache: cabc.Callable[[float], None] = dc.field(
        default=lambda _seconds: None, kw_only=True
    )
    release_cache: cabc.Callable[[], None] = dc.field(
        default=lambda: None, kw_only=True
    )
    # The transaction's own state is never a constructor argument, so no
    # caller can pass a phase where the managed server belongs.
    _phase: Phase = dc.field(default="idle", init=False)
    _attempts: int = dc.field(default=0, init=False)
    _next_action: float = dc.field(default=0.0, init=False)
    _last_fault: str | None = dc.field(default=None, init=False)
    _cooling: float = dc.field(default=0.0, init=False)
    _trigger: str = dc.field(default="manual", init=False)
    drain_age: recovery_starvation.RetainedDrainAge = dc.field(
        default_factory=recovery_starvation.RetainedDrainAge, kw_only=True
    )
    _roots_grace: recovery_roots.VisibleRootsGrace = dc.field(
        default_factory=recovery_roots.VisibleRootsGrace, init=False
    )
    # Derived from ``marker``: the one fact the unit's own condition reads.
    barrier: RecoveryBarrier = dc.field(init=False)

    def __post_init__(self) -> None:
        """Derive the barrier handle from the marker path."""
        self.barrier = new_barrier(self.marker)

    def describe(self, now: float) -> dict[str, object]:
        """Describe the transaction for the status document at ``now``.

        Returns
        -------
        dict[str, object]
            The phase, failures, faults, retry, cooldown, roots delay and outlook.
        """
        outlook = recovery_outlook.outlook(
            self._reading(now, seconds_since(self.drain_age.since, now)),
            is_idle=self._phase == "idle",
            has_attempts_left=self._attempts < RECOVERY_FAILURE_LIMIT,
        )
        return {
            "phase": self._phase,
            "attempts": self._attempts,
            "last_fault": self._last_fault,
            "retry_in": round(max(0.0, self._next_action - now), 3),
            "cooling_for": round(max(0.0, self._cooling - now), 3),
            "roots_waited": round(self._roots_grace.elapsed(now), 3),
            "automatic": outlook.automatic,
            "opens_in": outlook.rounded_opens_in(),
            "pending": outlook.pending,
        }

    def request(self, trigger: str, now: float) -> dict[str, object]:
        """Open one transaction, or report the running one.

        Parameters
        ----------
        trigger : str
            ``starved`` for the automatic policy, ``manual`` for an operator.
        now : float
            Current monotonic time.

        Returns
        -------
        dict[str, object]
            The transaction's description plus ``blocked``: empty when it is
            running, otherwise why it must not start.
        """
        if self._phase != "idle":
            return self.describe(now) | {"blocked": ""}
        reason = recovery_starvation.refusal(self.fault_kind())
        if not reason:
            # Held now as well as on the first tick: a group composed between
            # the two would be running when the stop is queued.
            self.hold_cache(RECOVERY_MAX_RETRY_SECONDS)
            self._begin(trigger, now)
        return self.describe(now) | {"blocked": reason}

    def premise_lapsed(self) -> bool:
        """Whether attribution emptied the retained set before the stop.

        Returns
        -------
        bool
            True for an automatic transaction before its stop with nothing held.
        """
        return (
            self._trigger == "starved"
            and self._phase in {"quiescing", "stopping"}
            and self.counts().server_drain == 0
        )

    def tick(self, now: float) -> None:
        """Advance at most one step at ``now``; the machine holds no clock."""
        if self._phase == "idle":
            self._starved(now)
            return
        # Renewed on every tick, backoff included, so the window stays shut.
        self.hold_cache(RECOVERY_MAX_RETRY_SECONDS)
        if now < self._next_action:
            return
        if self.premise_lapsed():
            # Attribution returned every retained token before the stop.
            recovery_abandon.retire(self, now)
            return
        self._step(now)

    def expedite(self, now: float) -> None:
        """Make the next phase step due at ``now`` without spending an attempt."""
        self._next_action = now

    def record_fault(self, fault: str | None) -> None:
        """Carry the last fault to status without spending an attempt."""
        self._last_fault = fault

    def request_stop(self) -> None:
        """Ask the manager to stop the cache; an unreadable one is refused."""
        stop_cache(self.cache, self.fault_kind())

    def reclaim_after_accounting(self) -> None:
        """Retire a barrier an interrupted transaction left behind."""
        reclaim_after_accounting(
            cache_mode=self.cache_mode, barrier=self.barrier, cache=self.cache
        )

    def _reading(self, now: float, drain_age: float) -> StarvationReading:
        """Read every input of the automatic trigger at one instant.

        Returns
        -------
        StarvationReading
            The reading the trigger acts on and status describes.
        """
        return recovery_starvation.StarvationReading(
            cache_mode=self.cache_mode,
            policy=self.policy,
            cooling=self._cooling,
            now=now,
            counts=self.counts(),
            fault_kind=self.fault_kind(),
            zero_visible_roots=self.zero_visible_roots(),
            drain_age=drain_age,
        )

    def _starved(self, now: float) -> None:
        """Open the automatic transaction only for live-cache starvation."""
        age = self.drain_age.observe(self.counts().server_drain, now=now)
        reading = self._reading(now, age)
        reason = recovery_starvation.starvation(reading)
        if reason is not None:
            self._begin("starved", now, reason)
            if recovery_starvation.proof(reading) == "stale":
                self.metrics.emit(
                    "cache_recovery", phase=self._phase, recovery_stale_openings=1
                )

    def _begin(self, trigger: str, now: float, reason: str = "") -> None:
        """Open one transaction and announce it once, with the reason if known."""
        self._trigger = trigger
        self._roots_grace.reset()
        self.advance("quiescing", now)
        with contextlib.suppress(OSError):
            why = f" ({reason})" if reason else ""
            log(
                f"{trigger} recovery of the managed cache{why}: writing the "
                f"restart barrier {self.barrier.path}"
            )

    def _step(self, now: float) -> None:
        """Carry out the current phase's due action by phase name."""
        match self._phase:
            case "quiescing":
                self._write_barrier(now)
            case "stopping":
                self._try_stop(now)
            case "accounting":
                self._account(now)
            case "restarting":
                self._try_start(now)

    def _write_barrier(self, now: float) -> None:
        """Write the barrier before asking the cache to stop."""
        try:
            self.barrier.write()
        except OSError as error:
            self.fail(now, f"cannot write {self.barrier.path}: {error}")
            return
        self.advance("stopping", now)

    def _try_stop(self, now: float) -> None:
        """Queue the stop, retrying without bound: abandoning strands the barrier."""
        # Spares cached compiles; groups composed without the cache don't count.
        if reason := recovery_starvation.blocked(self.counts(), self.fault_kind()):
            self._roots_grace.reset()
            self.fail(now, reason)
            return
        # A manual stop is exempt: its evidence is the operator's own.
        evidence = recovery_roots.RootsEvidence(
            self._trigger == "starved",
            self.zero_visible_roots(),
            self.roots_are_visible(),
        )
        verdict = recovery_roots.stop_verdict(self._roots_grace, evidence, now)
        if verdict == "waiting":
            self.fail(now, "the visible compiler roots proof lapsed before stopping")
            return
        try:
            self.request_stop()
        except SystemdError as error:
            self.fail(now, str(error))
            return
        if verdict == "deadline":
            waited = self._roots_grace.elapsed(now)
            report_deadline_stop(waited, self._phase, self.metrics)
        self.advance("accounting", now)

    # Bound to the module that owns the stopped-empty proof.
    _account: typ.ClassVar = recovery_account.account

    def _try_start(self, now: float) -> None:
        """Clear the barrier, restart the cache, and give up after the limit.

        A barrier that cannot be removed would leave the start skipped by the
        unit's own condition, so it is a failed step like any other.
        """
        # Released only once the start is accepted: a refused start leaves the
        # server stopped, and a compiler composed then would start an
        # unaccountable server of its own.
        try:
            self.barrier.clear()
            self.cache.start()
        except (OSError, SystemdError) as error:
            self.fail(now, restart_fault(error, self.barrier))
            if self._attempts >= RECOVERY_FAILURE_LIMIT:
                self.metrics.emit(
                    "cache_recovery", phase=self._phase, recovery_failures=1
                )
                self.finish(now)
            return
        self.release_cache()
        # Retire earlier attempts' faults: an idle fault means the end failed.
        self._last_fault = None
        self.finish(now)

    def advance(self, phase: Phase, now: float) -> None:
        """Record one successful action and move to the next phase."""
        self._phase = phase
        self._attempts = 0
        self._last_fault = None
        self._next_action = now
        self.metrics.emit("cache_recovery", **gauge_fields(self.counts()), phase=phase)

    def finish(self, now: float) -> None:
        """End the transaction, leaving the cooldown before another may start.

        A restart that could not be issued still ends it: accounting is
        complete and the tokens have returned, so withholding progress would
        only hide the fault.

        ``recovery_completions`` counts the transactions that ended; a faulted
        one shares its transaction with a ``recovery_failures`` record.
        """
        self._phase = "idle"
        self._attempts = 0
        self._next_action = 0.0
        self._roots_grace.reset()
        faulted = self._last_fault is not None
        self._cooling = now + recovery_starvation.cooldown_after(faulted=faulted)
        self.metrics.emit(
            "cache_recovery",
            **gauge_fields(self.counts()),
            phase=self._phase,
            recovery_completions=1,
        )

    def fail(self, now: float, fault: str) -> None:
        """Record one failed action, back off, and keep the fault visible."""
        self._attempts += 1
        detail = ascii(fault[:400])[1:-1]
        changed = detail != self._last_fault
        self._last_fault = detail
        self._next_action = now + min(
            RECOVERY_RETRY_SECONDS * self._attempts, RECOVERY_MAX_RETRY_SECONDS
        )
        # Counted per failure, not per distinct message; only the journal line
        # is deduplicated.
        self.metrics.emit("cache_recovery", phase=self._phase, recovery_attempts=1)
        if changed:
            with contextlib.suppress(OSError):
                log(f"cache recovery: {detail}")
        if self._attempts == RECOVERY_FAILURE_LIMIT:
            report_exhaustion(self._phase, self.metrics)
