"""Recover shared admission when detached cache work retains its tokens.

An interrupted cached compilation can leave accepted work inside the managed
sccache server after its compiler scope has emptied. Admission holds that
token while the server shows work no other cached group can own; attribution
returns it when that work ends, and this module is the fallback for work that
never ends or cannot be measured. It drives bounded, retried steps: write the
barrier, stop the cache, wait for accounting, then clear it and start the cache.

No operation here releases a token. Time
authorizes one thing only: an automatic stop whose visible roots outlast
``RECOVERY_ROOTS_GRACE_SECONDS`` with nothing cached moving. A refused stop
retries for ever; accounting waits for the strict stopped-and-empty proof.
"""

import contextlib
import dataclasses as dc
import typing as typ

from buildlimits import (
    recovery_guidance,
    recovery_outlook,
    recovery_starvation,
    status_snapshot,
)
from buildlimits import recovery_policy as policy_core
from buildlimits.cache_backend import (
    CacheError,
    LiveCacheWorkError,
    StoppedPopulatedCacheError,
)
from buildlimits.journal import log
from buildlimits.journal_priority import Priority
from buildlimits.metrics import Metrics, MetricsPort, gauge_fields
from buildlimits.recovery_guidance import report_deadline_stop, report_failure
from buildlimits.recovery_policy import RECOVERY_FAILURE_LIMIT as RECOVERY_FAILURE_LIMIT
from buildlimits.recovery_policy import RECOVERY_MAX_RETRY_SECONDS
from buildlimits.recovery_policy import RECOVERY_RETRY_SECONDS as RECOVERY_RETRY_SECONDS
from buildlimits.recovery_policy import Phase as Phase
from buildlimits.recovery_reclaim import (
    new_barrier,
    reclaim_after_accounting,
    restart_fault,
)
from buildlimits.recovery_stop import request_stop as stop_cache
from buildlimits.systemd import SystemdError

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.admission_state import Counts
    from buildlimits.cache_backend import DetachedCacheBackend
    from buildlimits.recovery_barrier import RecoveryBarrier
    from buildlimits.recovery_starvation import StarvationReading


@dc.dataclass(slots=True)
class Transaction:
    """Driver-owned state cell read by recovery guidance and the watch."""

    policy: str
    _state: policy_core.State = dc.field(default_factory=policy_core.State)

    @property
    def state(self) -> policy_core.State:
        """The immutable snapshot currently shared with readers."""
        return self._state


@dc.dataclass(slots=True)
class RecoveryInputs:
    """Observe admission and drain state independently of the recovery driver.

    Attributes
    ----------
    counts : Callable[[], Counts]
        Reads the admission gauges; this machine never advances them.
    fault_kind : Callable[[], str | None]
        Classifies the drain probe's last fault; a manager fault never stops the cache.
    zero_visible_roots : Callable[[], bool]
        Whether the probe established zero visible roots; unproven answers
        False and releases no token.
    cache_mode : str
        Only ``sccache`` owns the barrier and server.
    """

    counts: cabc.Callable[[], Counts] = dc.field(kw_only=True)
    fault_kind: cabc.Callable[[], str | None] = dc.field(kw_only=True)
    zero_visible_roots: cabc.Callable[[], bool] = dc.field(
        default=lambda: False, kw_only=True
    )
    cache_mode: str = dc.field(default="sccache", kw_only=True)

    def reading(
        self,
        transaction: Transaction,
        now: float,
        drain_age: float,
        *,
        counts: Counts | None = None,
    ) -> StarvationReading:
        """Read every input of the automatic trigger at one instant.

        Returns
        -------
        StarvationReading
            The reading the trigger acts on and status describes.
        """
        return recovery_starvation.StarvationReading(
            cache_mode=self.cache_mode,
            policy=transaction.policy,
            cooling=transaction.state.cooling,
            now=now,
            counts=self.counts() if counts is None else counts,
            fault_kind=self.fault_kind(),
            zero_visible_roots=self.zero_visible_roots(),
            drain_age=drain_age,
        )


@dc.dataclass(slots=True)
class CacheRecovery:
    """Stop, account for, and restart the managed cache as one transaction.

    Parameters
    ----------
    transaction : Transaction
        ``manual`` acts only on operator request; ``starved`` also opens on
        starved cache work.
    cache : DetachedCacheBackend
        The managed server, whose control verbs queue jobs.
    marker : Path
        The restart barrier; the unit refuses to start while the file exists,
        so no cache returns before its work is accounted.
    inputs : RecoveryInputs
        Shared admission and drain observations for the driver and watch.
    roots_are_visible : Callable[[], bool]
        Whether the probe established a visible root; unknown answers False,
        so it never starts the stop's grace.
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

    transaction: Transaction
    cache: DetachedCacheBackend
    marker: Path
    inputs: RecoveryInputs = dc.field(kw_only=True)
    roots_are_visible: cabc.Callable[[], bool] = dc.field(
        default=lambda: False, kw_only=True
    )
    metrics: MetricsPort = dc.field(default_factory=Metrics, kw_only=True)
    hold_cache: cabc.Callable[[float], None] = dc.field(
        default=lambda _seconds: None, kw_only=True
    )
    release_cache: cabc.Callable[[], None] = dc.field(
        default=lambda: None, kw_only=True
    )
    drain_age: recovery_starvation.RetainedDrainAge = dc.field(
        default_factory=recovery_starvation.RetainedDrainAge, kw_only=True
    )
    # Derived from ``marker``: the one fact the unit's own condition reads.
    barrier: RecoveryBarrier = dc.field(init=False)

    def __post_init__(self) -> None:
        """Derive the barrier handle from the marker path."""
        self.barrier = new_barrier(self.marker)

    @property
    def state(self) -> policy_core.State:
        """Read the current immutable transaction snapshot."""
        return self.transaction.state

    def replace_state_for_test(self, state: policy_core.State) -> None:
        """Seed one immutable state snapshot for a focused driver test."""
        self.transaction._state = state

    def _commit_state(self, state: policy_core.State) -> None:
        """Publish one immutable snapshot through the driver-owned cell."""
        self.transaction._state = state

    def outlook(
        self, now: float, *, counts: Counts | None = None
    ) -> recovery_outlook.Outlook:
        """Observe automatic recovery eligibility without advancing the machine.

        Returns
        -------
        recovery_outlook.Outlook
            Eligibility and pending work at this instant.
        """
        return recovery_outlook.project(
            self.state,
            self.inputs.reading(
                self.transaction, now, self.drain_age.elapsed(now), counts=counts
            ),
        )

    def describe(self, now: float) -> dict[str, object]:
        """Describe the transaction for the status document at ``now``.

        Returns
        -------
        dict[str, object]
            The phase, failures, faults, retry, cooldown, roots delay and outlook.
        """
        return status_snapshot.recovery_document(
            recovery_outlook.RecoverySnapshot(now, self.state, self.outlook(now))
        )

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
        if self.state.phase != "idle":
            return self.describe(now) | {"blocked": ""}
        reason = recovery_starvation.refusal(self.inputs.fault_kind())
        if not reason:
            # Held now as well as on the first tick: a group composed between
            # the two would be running when the stop is queued.
            self.hold_cache(RECOVERY_MAX_RETRY_SECONDS)
            self._begin(trigger, now)
        return self.describe(now) | {"blocked": reason}

    def tick(self, now: float) -> None:
        """Drive one synchronous operation, committing only its returned result."""
        if self.state.phase == "idle":
            self._starved(now)
            return
        self.hold_cache(RECOVERY_MAX_RETRY_SECONDS)
        reading = self.inputs.reading(
            self.transaction, now, self.drain_age.elapsed(now)
        )
        plan = policy_core.plan_tick(
            self.state, reading, visible=self.roots_are_visible()
        )
        if self.state.phase == "accounting" and now >= self.state.next_action:
            self.drain_age.record(reading.counts.server_drain, now=now)
        self._commit_state(plan.state)
        if plan.refusal:
            self._apply(plan, policy_core.Failed(plan.refusal), now)
        elif plan.operation is not None:
            self._apply(plan, self._execute(plan.operation), now)

    def request_stop(self) -> None:
        """Ask the manager to stop the cache behind a written barrier."""
        stop_cache(self.cache, self.inputs.fault_kind(), self.barrier)

    def reclaim_after_accounting(self) -> None:
        """Retire a barrier an interrupted transaction left behind."""
        reclaim_after_accounting(
            cache_mode=self.inputs.cache_mode, barrier=self.barrier, cache=self.cache
        )

    def _starved(self, now: float) -> None:
        """Open the automatic transaction only for live-cache starvation."""
        self.drain_age.record(self.inputs.counts().server_drain, now=now)
        reading = self.inputs.reading(
            self.transaction, now, self.drain_age.elapsed(now)
        )
        recovery_guidance.warn_if_stale(self.drain_age, reading)
        reason = recovery_starvation.starvation(reading)
        if reason is not None:
            self.hold_cache(RECOVERY_MAX_RETRY_SECONDS)
            self._begin("starved", now, reason)
            if recovery_starvation.proof(reading) == "stale":
                self.metrics.emit(
                    "cache_recovery", phase=self.state.phase, recovery_stale_openings=1
                )

    def _begin(self, trigger: str, now: float, reason: str = "") -> None:
        """Open one transaction and announce it once, with the reason if known."""
        self._commit_state(policy_core.opening(self.state, trigger, now))
        self.metrics.emit(
            "cache_recovery",
            **gauge_fields(self.inputs.counts()),
            phase=self.state.phase,
        )
        with contextlib.suppress(OSError):
            why = f" ({reason})" if reason else ""
            log(
                f"{trigger} recovery of the managed cache{why}: writing the "
                f"restart barrier {self.barrier.path}",
                priority=Priority.WARNING,
            )

    def _execute(self, operation: policy_core.Operation) -> policy_core.Result:
        """Interpret a single ordered operation, e.g. clear before queuing start.

        Returns
        -------
        policy_core.Result
            Observed success, accounting wait or failed attempt.
        """
        try:
            match operation:
                case "write":
                    self.barrier.write()
                case "stop":
                    self.request_stop()
                case "account":
                    return policy_core.accounting_result(self.cache.accounted_drain())
                case "restart" | "retire":
                    return self._restart()
        except (LiveCacheWorkError, StoppedPopulatedCacheError) as error:
            return policy_core.Pending(str(error))
        except (CacheError, SystemdError, OSError) as error:
            if operation == "write":
                return policy_core.Failed(f"cannot write {self.barrier.path}: {error}")
            return policy_core.Failed(str(error))
        return policy_core.Accepted()

    def _restart(self) -> policy_core.Result:
        """Clear first so the manager sees an unblocked unit condition.

        Returns
        -------
        policy_core.Result
            Whether the manager accepted the start.
        """
        try:
            self.barrier.clear()
            self.cache.start()
        except (OSError, SystemdError) as error:
            return policy_core.Failed(restart_fault(error, self.barrier))
        return policy_core.Accepted()

    def _apply(
        self, plan: policy_core.Plan, result: policy_core.Result, now: float
    ) -> None:
        """Feed the result back before publishing the next phase."""
        previous = plan.state
        updated, failed = policy_core.completed_state(plan, result, now)
        self._commit_state(updated)
        if failed is not None:
            report_failure(previous, failed, self.metrics)
            if plan.operation == "retire" and updated.phase != "idle":
                self._restore(now)
        if updated.phase == previous.phase:
            return
        if plan.is_deadline:
            report_deadline_stop(
                previous.roots_waited(now), previous.phase, self.metrics
            )
        if updated.phase == "idle":
            self._finished(plan, now)
        else:
            self.metrics.emit(
                "cache_recovery",
                **gauge_fields(self.inputs.counts()),
                phase=updated.phase,
            )

    def _restore(self, now: float) -> None:
        """Restore the barrier after failed retirement in case new work arrives."""
        try:
            self.barrier.write()
        except OSError as error:
            reason = f"cannot restore {self.barrier.path}: {error}"
            previous = self.state
            self._commit_state(policy_core.failure(previous, now, reason))
            report_failure(previous, self.state, self.metrics)

    def _finished(self, plan: policy_core.Plan, now: float) -> None:
        """Release permission only after a successful restart acknowledgement."""
        if plan.operation == "retire":
            self.drain_age.record(0, now=now)
        if self.state.last_fault is None:
            self.release_cache()
            if plan.operation == "retire":
                with contextlib.suppress(OSError):
                    log(
                        "cache recovery: attribution returned every retained "
                        "token; the cache was not stopped"
                    )
        else:
            self.metrics.emit(
                "cache_recovery", phase=plan.state.phase, recovery_failures=1
            )
        self.metrics.emit(
            "cache_recovery",
            **gauge_fields(self.inputs.counts()),
            phase="idle",
            recovery_completions=1,
        )
