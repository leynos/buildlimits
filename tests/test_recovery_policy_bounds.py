"""Generate recovery phases to check quiet backoff and bounded restore failures."""

import dataclasses as dc

from cache_recovery_helpers import gauges
from hypothesis import given
from hypothesis import strategies as st

from buildlimits import recovery_policy as policy
from buildlimits.recovery_starvation import StarvationReading


@given(
    state=st.builds(
        policy.State,
        phase=st.sampled_from([
            "idle",
            "quiescing",
            "stopping",
            "accounting",
            "restarting",
        ]),
        attempts=st.integers(min_value=0, max_value=100),
        roots_since=st.one_of(st.none(), st.floats(min_value=0, max_value=100000)),
        trigger=st.sampled_from(["manual", "starved"]),
    ),
    now=st.integers(min_value=0, max_value=100000),
    reason=st.text(max_size=800),
    visible=st.booleans(),
)
def test_backoff_retirement_and_restore_bounds(
    state: policy.State, now: int, reason: str, *, visible: bool
) -> None:
    """Generated phases preserve quiet backoff, retirement and retry bounds."""
    state = dc.replace(state, next_action=float(now + 1))
    reading = StarvationReading(
        "sccache",
        "starved",
        0.0,
        float(now),
        gauges(server_drain=0),
        "",
        False,
        0.0,
    )
    waiting = policy.plan_tick(state, reading, visible=visible)
    assert waiting.operation is None, "no host operation before its scheduled time"
    due = policy.plan_tick(
        dc.replace(state, next_action=float(now)), reading, visible=visible
    )
    if state.phase == "idle":
        assert due.operation is None, "idle cannot issue a host operation"
    if due.operation == "retire":
        assert due.state.roots_since is None, "retirement clears interrupted grace"
    failed, reportable = policy.restore_failed(state, reason, float(now))
    assert failed == reportable, "restoration reports the state it retains"
    assert failed.last_fault == reason[:400], "fault evidence has a bounded size"
    assert now <= failed.next_action <= now + policy.RECOVERY_MAX_RETRY_SECONDS, (
        "restoration schedules a retry within the maximum delay"
    )
