"""Pure recovery decisions. One plan owns at most one synchronous operation.

Recovery transitions are replayable values so host effects stay in
:mod:`buildlimits.cache_recovery`. Each poll passes an immutable
:class:`State`, a starvation reading with admission gauges, and root visibility
to :func:`plan_tick`, which selects at most one operation. After the driver
executes that operation, :func:`completed_state` consumes the plan, typed
:class:`Result` and observation time. The policy
reuses :mod:`buildlimits.recovery_starvation` and
:mod:`buildlimits.recovery_roots`. The focused replay and invariant tests live
in :mod:`tests.test_recovery_policy`.
"""

import dataclasses as dc
import enum
import typing as typ

from buildlimits import recovery_roots, recovery_starvation

if typ.TYPE_CHECKING:
    from buildlimits.recovery_starvation import StarvationReading

RECOVERY_RETRY_SECONDS = 30.0
RECOVERY_MAX_RETRY_SECONDS = 120.0
RECOVERY_FAILURE_LIMIT = 8

type Phase = typ.Literal["idle", "quiescing", "stopping", "accounting", "restarting"]
type Operation = typ.Literal["write", "stop", "account", "restart", "retire"]


@dc.dataclass(frozen=True, slots=True)
class State:
    """Transaction facts at a poll boundary. All times are monotonic."""

    phase: Phase = "idle"
    attempts: int = 0
    next_action: float = 0.0
    last_fault: str | None = None
    cooling: float = 0.0
    trigger: str = "manual"
    roots_since: float | None = None

    def roots_waited(self, now: float) -> float:
        """Return elapsed grace, zero for an interrupted run.

        Returns
        -------
        float
            Seconds of continuous visible roots.
        """
        return recovery_roots.VisibleRootsGrace(self.roots_since).elapsed(now)


@dc.dataclass(frozen=True, slots=True)
class Plan:
    """A poll decision before any host interaction, including a refused stop."""

    state: State
    operation: Operation | None = None
    refusal: str = ""
    is_deadline: bool = False
    record_drain: bool = False


class AccountingFact(enum.Enum):
    """Validated backend accounting evidence for the recovery policy."""

    EMPTY = "empty"
    REMAINING = "remaining"
    INVALID = "invalid"


@dc.dataclass(frozen=True, slots=True)
class Accepted:
    """The operation returned successfully, including a queued manager job."""


@dc.dataclass(frozen=True, slots=True)
class Pending:
    """A live or populated cache requires another accounting observation."""

    reason: str


@dc.dataclass(frozen=True, slots=True)
class Failed:
    """A host failure spends one attempt."""

    reason: str


type Result = Accepted | Pending | Failed


def opening(state: State, trigger: str, now: float) -> State:
    """Start a transaction after the caller authorizes it.

    For example, an accepted manual request enters quiescing.

    Returns
    -------
    State
        Initial state before writing the barrier.
    """
    return State("quiescing", next_action=now, trigger=trigger, cooling=state.cooling)


def plan_tick(state: State, reading: StarvationReading, *, visible: bool) -> Plan:
    """Select one due operation. For example, a late cached grant blocks stop.

    Returns
    -------
    Plan
        Due operation, wait or refusal.
    """
    if state.phase == "idle" or reading.now < state.next_action:
        return _backoff(state, reading, visible=visible)
    if _can_retire(state, reading):
        return Plan(dc.replace(state, roots_since=None), "retire")
    if state.phase == "quiescing":
        return Plan(state, "write")
    if state.phase == "stopping":
        return _stop(state, reading, visible=visible)
    if state.phase == "accounting":
        return Plan(
            state,
            None if reading.counts.server_drain else "account",
            record_drain=True,
        )
    return Plan(state, "restart")


def _backoff(state: State, reading: StarvationReading, *, visible: bool) -> Plan:
    """Break interrupted grace without starting a new clock or spending a retry.

    Returns
    -------
    Plan
        Observation only, even when the stop would otherwise be authorized.
    """
    if _can_retire(state, reading):
        state = dc.replace(state, roots_since=None)
    if state.phase == "stopping" and state.roots_since is not None:
        return Plan(_stop(state, reading, visible=visible).state)
    return Plan(state)


def _can_retire(state: State, reading: StarvationReading) -> bool:
    """Retire an automatic attempt if the drain cleared before service stop.

    Returns
    -------
    bool
        Whether recovery can finish without interrupting the cache service.

    Examples
    --------
    A manual stop continues even when the last drain token has returned.
    """
    return (
        state.trigger == "starved"
        and state.phase in {"quiescing", "stopping"}
        and not reading.counts.server_drain
    )


def _stop(state: State, reading: StarvationReading, *, visible: bool) -> Plan:
    """Recheck movement before timing roots. Unknown roots break the run.

    Returns
    -------
    Plan
        Stop authorization or the reason for retry.
    """
    if reason := recovery_starvation.blocked(reading.counts, reading.fault_kind):
        return Plan(dc.replace(state, roots_since=None), refusal=reason)
    grace = recovery_roots.VisibleRootsGrace(state.roots_since)
    evidence = recovery_roots.RootsEvidence(
        state.trigger == "starved", reading.zero_visible_roots, visible
    )
    verdict, roots_since = recovery_roots.stop_verdict(grace, evidence, reading.now)
    observed = dc.replace(state, roots_since=roots_since)
    if verdict == "waiting":
        reason = "the visible compiler roots proof lapsed before stopping"
        return Plan(observed, refusal=reason)
    return Plan(observed, "stop", is_deadline=verdict == "deadline")


def failure(state: State, now: float, reason: str) -> State:
    """Schedule bounded backoff, e.g. the first failure waits 30 seconds.

    Returns
    -------
    State
        Retry state with the bounded fault.
    """
    attempts = state.attempts + 1
    delay = min(RECOVERY_RETRY_SECONDS * attempts, RECOVERY_MAX_RETRY_SECONDS)
    return dc.replace(
        state,
        attempts=attempts,
        last_fault=reason[:400],
        next_action=now + delay,
    )


def restore_failed(state: State, reason: str, now: float) -> tuple[State, State]:
    """Schedule a failed barrier restoration and return its reportable state.

    The restoration failure spends one retry just like other host failures,
    but it does not apply the restart or retirement terminal limit.

    Returns
    -------
    tuple[State, State]
        The next transaction state and the failure state to report.
    """
    failed = failure(state, now, reason)
    return failed, failed


def completed_state(
    plan: Plan, result: Result, now: float
) -> tuple[State, State | None]:
    """Apply one observation and return state plus reportable failure.

    Returns
    -------
    tuple[State, State | None]
        The next state and, for failed feedback, its retry state before any
        terminal cooldown is applied. A queued stop still needs accounting
        proof before restart.
    """
    state = plan.state
    match result:
        case Pending():
            return dc.replace(
                state, last_fault=result.reason[:400], next_action=now
            ), None
        case Failed():
            failed = failure(state, now, result.reason)
            if (
                plan.operation in {"restart", "retire"}
                and failed.attempts >= RECOVERY_FAILURE_LIMIT
            ):
                return _finish(failed, now), failed
            return failed, failed
        case Accepted():
            return _accepted(plan, now), None


def _accepted(plan: Plan, now: float) -> State:
    """Advance only an acknowledged operation.

    Returns
    -------
    State
        Next phase after success.

    Raises
    ------
    ValueError
        If a caller acknowledges an absent operation.
    """
    state = plan.state
    phase: Phase
    match plan.operation:
        case "write":
            phase = "stopping"
        case "stop":
            phase = "accounting"
        case "account":
            phase = "restarting"
        case "restart" | "retire":
            return _finish(dc.replace(state, last_fault=None), now)
        case None:
            msg = "no recovery operation to acknowledge"
            raise ValueError(msg)
    return dc.replace(state, phase=phase, attempts=0, next_action=now, last_fault=None)


def _finish(state: State, now: float) -> State:
    """Keep terminal faults visible throughout the longer failure cooldown.

    Returns
    -------
    State
        Idle state with a cooldown.
    """
    delay = recovery_starvation.cooldown_after(faulted=state.last_fault is not None)
    return State(
        last_fault=state.last_fault, cooling=now + delay, trigger=state.trigger
    )


def accounting_result(fact: AccountingFact) -> Result:
    """Translate validated accounting evidence into recovery feedback.

    Returns
    -------
    Result
        Acceptance only for proven emptiness, otherwise a retryable fault.
    """
    match fact:
        case AccountingFact.EMPTY:
            return Accepted()
        case AccountingFact.REMAINING:
            return Failed("cache accounting did not prove emptiness")
        case AccountingFact.INVALID:
            return Failed("invalid cache accounting observation")
    typ.assert_never(fact)
