"""Replay permission, barrier and transaction-opening effects without a host."""

import pytest

from buildlimits import recovery_policy as policy


@pytest.mark.parametrize(
    ("operation", "result", "expected_phase", "expected"),
    [
        ("restart", policy.Accepted(), "idle", (policy.ReleaseCache(),)),
        ("restart", policy.Failed("refused"), "restarting", ()),
        (
            "retire",
            policy.Accepted(),
            "idle",
            (policy.ResetDrainAge(), policy.ReleaseCache()),
        ),
        ("retire", policy.Failed("refused"), "stopping", (policy.RestoreBarrier(),)),
    ],
)
def test_completion_effects_preserve_permission_and_barrier_rules(
    operation: policy.Operation,
    result: policy.Accepted | policy.Failed,
    expected_phase: policy.Phase,
    expected: tuple[policy.Effect, ...],
) -> None:
    """Only acknowledged starts release permission, failed retirements restore."""
    state = policy.State("stopping" if operation == "retire" else "restarting")
    plan = policy.Plan(state, operation)
    updated, _, effects = policy.completed_state(plan, result, 10.0)
    assert updated.phase == expected_phase, "only success completes recovery"
    assert effects == expected, "the replay decides every permission effect"


@pytest.mark.parametrize("operation", ["restart", "retire"])
def test_exhausted_completion_keeps_permission(operation: policy.Operation) -> None:
    """Terminal failure resets retirement age without releasing cache custody."""
    state = policy.State("restarting", attempts=policy.RECOVERY_FAILURE_LIMIT - 1)
    updated, _, effects = policy.completed_state(
        policy.Plan(state, operation), policy.Failed("refused"), 10.0
    )
    assert updated.phase == "idle", "the exhausted attempt enters cooldown"
    assert effects == ((policy.ResetDrainAge(),) if operation == "retire" else ()), (
        "an unsuccessful start never releases permission"
    )


def test_opening_effects_refuse_unknown_manager_and_repeated_requests() -> None:
    """The opening policy decides refusal before its driver holds composition."""
    assert policy.manual_open(policy.State(), "manager", "manual").refusal, (
        "manager uncertainty refuses opening"
    )
    assert not policy.manual_open(policy.State("stopping"), None, "manual").effects, (
        "an active transaction consumes no opening effect"
    )
    assert policy.manual_open(policy.State(), None, "manual").effects == (
        policy.Open("manual"),
    ), "an authorized request opens once"


@pytest.mark.parametrize("policy_name", ["manual", "starved"])
def test_automatic_opening_uses_complete_starvation_evidence(policy_name: str) -> None:
    """A stale retained drain opens only for the opted-in automatic policy."""
    from cache_recovery_helpers import gauges

    from buildlimits.recovery_starvation import StarvationReading

    reading = StarvationReading(
        "sccache",
        policy_name,
        0.0,
        400.0,
        gauges(server_drain=1, queued=1),
        "live_work",
        False,
        400.0,
    )
    plan = policy.automatic_open(policy.State(), reading)
    if policy_name == "manual":
        assert not plan.effects, "manual policy cannot open automatically"
    else:
        assert len(plan.effects) == 1, "one observation opens one transaction"
        effect = plan.effects[0]
        assert isinstance(effect, policy.Open), "opening uses its typed effect"
        assert effect.trigger == "starved", "retain the automatic trigger"
        assert effect.is_stale, "the opening records the age-only proof"
        assert "400s" in effect.reason, "retain the observed retention age"
