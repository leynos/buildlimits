"""Replay recovery decisions with no manager, timer or storage fixture."""

import dataclasses as dc

import pytest
from cache_recovery_helpers import gauges
from hypothesis import given
from hypothesis import strategies as st

from buildlimits import recovery_policy as policy
from buildlimits import recovery_roots, recovery_starvation
from buildlimits.recovery_starvation import StarvationReading


@given(
    seconds=st.integers(min_value=0, max_value=3600),
    running=st.integers(min_value=0, max_value=1),
    visible=st.booleans(),
)
def test_replaying_a_stop_does_not_consume_the_observation(
    seconds: int, running: int, *, visible: bool
) -> None:
    """A late cached grant or an unknown observation defeats even old grace."""
    state = policy.State("stopping", trigger="starved", roots_since=0.0)
    reading = StarvationReading(
        "sccache",
        "starved",
        0.0,
        float(seconds),
        gauges(running=running, server_drain=1),
        "live_work",
        False,
        300.0,
    )
    plan = policy.plan_tick(state, reading, visible=visible)
    assert plan == policy.plan_tick(
        dc.replace(state), dc.replace(reading), visible=visible
    ), "same input gives the same plan"
    if running or not visible:
        assert plan.refusal and plan.operation is None, (
            "a late grant or unknown roots must block stop"
        )
        assert plan.state.roots_since is None, "lost evidence breaks the grace period"
    elif plan.operation == "stop":
        assert plan.is_deadline, "visible roots need the deadline"
    assert state.roots_since == pytest.approx(0.0), "the input state is immutable"


@pytest.mark.parametrize(
    ("since", "evidence", "now", "expected"),
    [
        (
            None,
            recovery_roots.RootsEvidence(True, False, True),
            10.0,
            ("waiting", 10.0),
        ),
        (
            10.0,
            recovery_roots.RootsEvidence(True, False, True),
            10.0 + recovery_roots.RECOVERY_ROOTS_GRACE_SECONDS,
            ("deadline", 10.0),
        ),
        (
            10.0,
            recovery_roots.RootsEvidence(True, True, False),
            20.0,
            ("proven", None),
        ),
        (
            10.0,
            recovery_roots.RootsEvidence(False, False, True),
            20.0,
            ("exempt", None),
        ),
    ],
    ids=["start", "deadline", "roots-cleared", "manual"],
)
def test_stop_verdict_returns_next_clock_without_mutating_input(
    since: float | None,
    evidence: recovery_roots.RootsEvidence,
    now: float,
    expected: tuple[str, float | None],
) -> None:
    """A root observation returns its next clock value as data."""
    grace = recovery_roots.VisibleRootsGrace(since)

    verdict, next_since = recovery_roots.stop_verdict(grace, evidence, now)

    assert verdict == expected[0], "the evidence selects the stop result"
    assert next_since == expected[1], "the caller receives the next clock start"
    assert grace.since == since, "planning leaves the supplied clock unchanged"


@pytest.mark.parametrize("trigger", ["manual", "starved"])
def test_accounting_waits_for_positive_evidence(trigger: str) -> None:
    """Even a queued stop and zero retained tokens cannot authorize restart."""
    stop = policy.Plan(policy.State("stopping", trigger=trigger), "stop")
    accounting, _, _effects = policy.completed_state(stop, policy.Accepted(), 1.0)
    assert accounting.phase == "accounting", "a stop only queues the job"
    reading = StarvationReading(
        "sccache", trigger, 0.0, 2.0, gauges(), None, False, 0.0
    )
    observe = policy.plan_tick(accounting, reading, visible=False)
    assert observe.operation == "account", "zero tokens still need the empty proof"
    waiting, _, _effects = policy.completed_state(
        observe, policy.Pending("still live"), reading.now
    )
    failed, _, _effects = policy.completed_state(
        observe, policy.Failed("unknown"), reading.now
    )
    assert waiting.phase == failed.phase == "accounting", (
        "neither reading proves emptiness"
    )
    assert waiting.next_action == reading.now < failed.next_action, (
        "only a failed read incurs backoff"
    )
    assert policy.plan_tick(failed, reading, visible=False).operation is None, (
        "a retry cannot run early"
    )
    assert (
        policy.completed_state(observe, policy.Accepted(), reading.now)[0].phase
        == "restarting"
    ), "positive accounting permits restart"


def test_plan_requests_drain_recording_only_for_due_accounting() -> None:
    """The plan owns when accounting polls refresh retained-drain age."""
    reading = StarvationReading(
        "sccache", "manual", 0.0, 10.0, gauges(), None, False, 0.0
    )
    due = policy.plan_tick(
        policy.State("accounting", next_action=5.0), reading, visible=False
    )
    retained = policy.plan_tick(
        policy.State("accounting", next_action=5.0),
        dc.replace(reading, counts=gauges(server_drain=1)),
        visible=False,
    )
    early = policy.plan_tick(
        policy.State("accounting", next_action=11.0), reading, visible=False
    )
    other_phase = policy.plan_tick(
        policy.State("stopping", next_action=5.0), reading, visible=False
    )

    assert due.operation == "account" and due.record_drain, (
        "a due accounting read records the current drain"
    )
    assert retained.operation is None and retained.record_drain, (
        "a due retained-drain observation still refreshes drain age"
    )
    assert not early.record_drain, "a backoff poll cannot refresh drain age"
    assert not other_phase.record_drain, "other phases do not refresh drain age"


def test_failed_barrier_restore_returns_retry_and_reportable_failure() -> None:
    """A failed compensation is scheduled by policy without terminal cooldown."""
    previous = policy.State(
        "stopping",
        attempts=policy.RECOVERY_FAILURE_LIMIT - 1,
        next_action=5.0,
        last_fault=policy.Fault.OPERATION,
    )

    next_state = policy.restore_failed(previous, now=10.0)

    assert next_state.phase == "stopping", "compensation does not finish recovery"
    assert next_state.attempts == policy.RECOVERY_FAILURE_LIMIT, (
        "compensation failure spends one attempt"
    )
    assert next_state.last_fault is policy.Fault.BARRIER, (
        "the barrier failure remains reportable"
    )
    assert next_state.next_action == pytest.approx(130.0), "retry uses bounded backoff"
    assert next_state.cooling == previous.cooling, (
        "compensation avoids terminal cooldown"
    )
    assert previous.attempts == policy.RECOVERY_FAILURE_LIMIT - 1, (
        "policy leaves the prior transaction value unchanged"
    )


@pytest.mark.parametrize(
    ("fact", "expected_type", "expected_reason"),
    [
        (policy.AccountingFact.EMPTY, policy.Accepted, None),
        (
            policy.AccountingFact.REMAINING,
            policy.Failed,
            "cache accounting did not prove emptiness",
        ),
        (
            policy.AccountingFact.INVALID,
            policy.Failed,
            "invalid cache accounting observation",
        ),
    ],
    ids=["empty", "remaining", "invalid"],
)
def test_accounting_policy_consumes_validated_facts(
    fact: policy.AccountingFact,
    expected_type: type[policy.Result],
    expected_reason: str | None,
) -> None:
    """Only a typed empty fact authorizes restart after accounting."""
    result = policy.accounting_result(fact)

    assert isinstance(result, expected_type), "the fact selects typed feedback"
    if isinstance(result, policy.Failed):
        assert result.reason == expected_reason, "failure text explains the fact"


def test_an_absent_operation_cannot_be_acknowledged() -> None:
    """An idle poll cannot accidentally advance the transaction."""
    with pytest.raises(ValueError, match="no recovery operation"):
        policy.completed_state(policy.Plan(policy.State()), policy.Accepted(), 1.0)


@given(
    attempts=st.integers(min_value=0),
    now=st.floats(min_value=-1_000_000, max_value=1_000_000),
)
def test_failure_backoff_is_bounded_and_preserves_feedback(
    attempts: int, now: float
) -> None:
    """Every failure advances by the capped retry interval and keeps its typed category."""
    state = policy.failure(policy.State(attempts=attempts), now, policy.Fault.OPERATION)
    delay = min(
        policy.RECOVERY_RETRY_SECONDS * (attempts + 1),
        policy.RECOVERY_MAX_RETRY_SECONDS,
    )
    assert state.next_action == now + delay, "retry delay follows the bounded formula"
    assert state.attempts == attempts + 1, "one failure spends one attempt"
    assert state.last_fault is policy.Fault.OPERATION, (
        "policy state keeps the fault classification"
    )


@given(
    operation=st.sampled_from(["restart", "retire"]),
    reason=st.text(max_size=500),
    now=st.floats(min_value=-1_000_000, max_value=1_000_000),
)
def test_terminal_restart_and_retire_failures_enter_cooldown(
    operation: policy.Operation, now: float, reason: str
) -> None:
    """The last failed restart or retirement preserves its fault in cooldown."""
    phase: policy.Phase = "restarting" if operation == "restart" else "stopping"
    plan = policy.Plan(
        policy.State(phase, attempts=policy.RECOVERY_FAILURE_LIMIT - 1), operation
    )
    state, reported_failure, _effects = policy.completed_state(
        plan, policy.Failed(reason), now
    )
    assert state.phase == "idle", "the terminal failure finishes the transaction"
    assert state.cooling == now + recovery_starvation.cooldown_after(faulted=True), (
        "terminal failure uses the faulted cooldown"
    )
    assert state.last_fault is policy.Fault.OPERATION, (
        "terminal cooldown preserves the failure"
    )
    assert reported_failure is not None, "failure feedback remains reportable"
    assert reported_failure.attempts == policy.RECOVERY_FAILURE_LIMIT, (
        "reported feedback keeps the failed attempt before cooldown"
    )


@st.composite
def _accounting_cases(
    draw: st.DrawFn,
) -> tuple[policy.State, StarvationReading, bool]:
    """Generate accounting inputs across drain, fault, trigger and root visibility."""
    server_drain = draw(st.integers(min_value=0, max_value=5))
    trigger = draw(st.sampled_from(["manual", "starved"]))
    fault_kind = draw(
        st.sampled_from([None, "manager", "live_work", "stopped_populated"])
    )
    visible = draw(st.booleans())
    now = draw(st.floats(min_value=0, max_value=10_000))
    state = policy.State("accounting", next_action=0.0, trigger=trigger)
    reading = StarvationReading(
        cache_mode="sccache",
        policy=trigger,
        cooling=0.0,
        now=now,
        counts=gauges(server_drain=server_drain),
        fault_kind=fault_kind,
        zero_visible_roots=not visible,
        drain_age=now,
    )
    return state, reading, visible


@given(case=_accounting_cases())
def test_accounting_restarts_only_after_due_accounting_is_accepted(
    case: tuple[policy.State, StarvationReading, bool],
) -> None:
    """Generated accounting observations never plan restart before proof."""
    state, reading, visible = case
    plan = policy.plan_tick(state, reading, visible=visible)
    assert plan.operation != "restart", "accounting cannot skip its proof"
    assert (plan.operation == "account") is (reading.counts.server_drain == 0), (
        "only an empty retained drain is ready for an accounting read"
    )
    if plan.operation == "account":
        accepted, _, _effects = policy.completed_state(
            plan, policy.Accepted(), reading.now
        )
        pending, _, _effects = policy.completed_state(
            plan, policy.Pending("still running"), reading.now
        )
        failed, _, _effects = policy.completed_state(
            plan, policy.Failed("unreadable"), reading.now
        )
        assert accepted.phase == "restarting", "accepted proof enables restart"
        assert pending.phase == failed.phase == "accounting", (
            "waiting or failed proof cannot enable restart"
        )
    else:
        assert plan.operation is None, "a retained drain needs another observation"


@given(
    phase=st.sampled_from(["quiescing", "stopping"]),
    now=st.floats(min_value=0, max_value=10_000),
    reason=st.text(max_size=200),
)
def test_automatic_retirement_drops_root_grace_before_host_feedback(
    phase: policy.Phase, now: float, reason: str
) -> None:
    """Retirement never carries an old root proof through success or failure."""
    state = policy.State(phase, trigger="starved", roots_since=now / 2)
    reading = StarvationReading(
        "sccache", "starved", 0.0, now, gauges(), None, False, 0.0
    )
    plan = policy.plan_tick(state, reading, visible=False)
    assert plan.operation == "retire", "an empty automatic drain retires"
    assert plan.state.roots_since is None, (
        "the retired proof is discarded before effects"
    )
    failed, _, _effects = policy.completed_state(plan, policy.Failed(reason), now)
    accepted, _, _effects = policy.completed_state(plan, policy.Accepted(), now)
    assert failed.roots_since is None, "a failed retirement cannot revive old grace"
    assert accepted.roots_since is None, (
        "an accepted retirement cannot revive old grace"
    )


def test_lapsed_retirement_premise_during_backoff_restarts_root_grace() -> None:
    """A returned token during backoff cannot lend its old grace to a new drain."""
    state = policy.State(
        "stopping", attempts=5, next_action=660.0, trigger="starved", roots_since=0.0
    )
    returned = StarvationReading(
        "sccache", "starved", 0.0, 500.0, gauges(), "live_work", False, 0.0
    )
    backoff = policy.plan_tick(state, returned, visible=True)
    assert backoff.operation is None, "backoff still delays the next host operation"
    assert backoff.state.roots_since is None, "the absent drain breaks old root grace"

    renewed = StarvationReading(
        "sccache",
        "starved",
        0.0,
        501.0,
        gauges(server_drain=1),
        "live_work",
        False,
        0.0,
    )
    still_waiting = policy.plan_tick(backoff.state, renewed, visible=True)
    assert still_waiting.operation is None, "the new drain still waits for retry time"
    assert still_waiting.state.roots_since is None, (
        "the new drain starts without old grace"
    )

    due = policy.plan_tick(
        still_waiting.state, dc.replace(renewed, now=660.0), visible=True
    )
    assert due.refusal, "the new visible root begins a fresh grace period"
    assert due.state.roots_since == pytest.approx(660.0), (
        "fresh grace starts at the due retry"
    )
    deadline = policy.plan_tick(
        due.state, dc.replace(renewed, now=1_260.0), visible=True
    )
    assert deadline.operation == "stop" and deadline.is_deadline, (
        "only a complete fresh grace authorizes the deadline stop"
    )
