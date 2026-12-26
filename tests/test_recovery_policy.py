"""Replay recovery decisions with no manager, timer or storage fixture."""

import dataclasses as dc

import pytest
from cache_recovery_helpers import gauges
from hypothesis import given
from hypothesis import strategies as st

from buildlimits import recovery_policy as policy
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


@pytest.mark.parametrize("trigger", ["manual", "starved"])
def test_accounting_waits_for_positive_evidence(trigger: str) -> None:
    """Even a queued stop and zero retained tokens cannot authorize restart."""
    stop = policy.Plan(policy.State("stopping", trigger=trigger), "stop")
    accounting = policy.complete(stop, policy.Accepted(), 1.0)
    assert accounting.phase == "accounting", "a stop only queues the job"
    reading = StarvationReading(
        "sccache", trigger, 0.0, 2.0, gauges(), None, False, 0.0
    )
    observe = policy.plan_tick(accounting, reading, visible=False)
    assert observe.operation == "account", "zero tokens still need the empty proof"
    waiting = policy.complete(observe, policy.Pending("still live"), reading.now)
    failed = policy.complete(observe, policy.Failed("unknown"), reading.now)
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
        policy.complete(observe, policy.Accepted(), reading.now).phase == "restarting"
    ), "positive accounting permits restart"


def test_an_absent_operation_cannot_be_acknowledged() -> None:
    """An idle poll cannot accidentally advance the transaction."""
    with pytest.raises(ValueError, match="no recovery operation"):
        policy.complete(policy.Plan(policy.State()), policy.Accepted(), 1.0)
