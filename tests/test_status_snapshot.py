"""Status projection from application values without any live collaborators."""

import dataclasses as dc
import json
import typing as typ

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from buildlimits import status_render, status_snapshot
from buildlimits.admission_state import Counts
from buildlimits.priority_policy import PriorityClass
from buildlimits.recovery_outlook import Outlook, RecoverySnapshot
from buildlimits.recovery_policy import State


@pytest.fixture
def idle() -> status_snapshot.Snapshot:
    """Supply an idle local pool with unavailable descriptor enumeration."""
    return _idle_snapshot()


def _idle_snapshot() -> status_snapshot.Snapshot:
    """Build a fresh idle local snapshot for generated projection cases."""
    return status_snapshot.Snapshot(
        pool=status_snapshot.Pool(
            counts=Counts(0, 0, 0, 0, 0, 1, 0), device=None, backend="local"
        ),
        cache=status_snapshot.Cache(
            mode="direct",
            enabled=False,
            strays=(),
            fault=None,
            kind=None,
            attempts=0,
            action=None,
            fallback=False,
        ),
        recovery=RecoverySnapshot(10.0, State(), Outlook(False, None, False)),
        lifecycle=status_snapshot.Lifecycle(
            healthy=True,
            closing=False,
            restarting=False,
            stop_stage="none",
            health_reason=None,
        ),
        queued=(),
        groups=(),
        diagnostics=status_snapshot.Diagnostics(
            descriptors={"open": None, "sampling_errno": 13},
        ),
    )


def test_local_status_preserves_unknown_and_absent_sections(
    idle: status_snapshot.Snapshot,
) -> None:
    """Unknown resource usage must survive JSON without a synthetic zero."""
    document = json.loads(json.dumps(status_snapshot.project(idle)))
    assert document["pool_backend"] == "local", "identify the local pool"
    assert document["pool_scope"] == "supervisor", "local admission has one owner"
    assert document["capacity_source"] == "enforced", "local capacity is enforced"
    assert document["device"] is None, "a local pool has no shared device"
    assert document["descriptors"]["open"] is None, "enumeration was unavailable"
    assert document["descriptors"]["sampling_errno"] == 13, "preserve the cause"
    assert "cache_outcomes" not in document, "recording was disabled"
    assert "retention" not in document, "no active store"
    assert "compiling directly" in status_render.render(document), "direct mode"


@pytest.mark.parametrize(
    ("pending", "expected"), [(True, "draining"), (False, "blocked")]
)
def test_retained_group_readiness(
    idle: status_snapshot.Snapshot, *, pending: bool, expected: str
) -> None:
    """The same full ledger can require an operator or have recovery pending."""
    sample = dc.replace(
        idle,
        pool=status_snapshot.Pool(
            counts=Counts(1, 1, 0, 0, 1, 1, 0),
            device="/dev/guild",
            backend="guildmaster",
        ),
        cache=dc.replace(
            idle.cache,
            mode="sccache",
            fault="compiler remains",
            kind="live_work",
            action="recover",
            fallback=pending,
        ),
        recovery=RecoverySnapshot(
            10.0,
            State(phase="stopping", next_action=12.5) if pending else State(),
            Outlook(pending, None, pending),
        ),
        groups=(
            status_snapshot.Compiler(
                group="g1",
                state="server-drain",
                cached=True,
                metadata_available=False,
                label=None,
                directory=None,
                admitted=None,
            ),
        ),
        queued=(
            status_snapshot.Waiting(2, "compile", "/work", 7.0, PriorityClass.GATING),
        ),
    )
    document = json.loads(json.dumps(status_snapshot.project(sample)))
    assert document["pool_backend"] == "guildmaster", "identify the shared pool"
    assert document["pool_scope"] == "shared", "the device coordinates clients"
    assert document["capacity_source"] == "configured", "use configured capacity"
    assert document["admission"]["state"] == expected, "use the sampled outlook"
    assert document["cache_recovery"]["retry_in"] == pytest.approx(
        2.5 if pending else 0
    ), "one monotonic sample"
    assert document["queued"][0]["waiting_seconds"] == 3, "use the same instant"
    assert document["groups"][0]["running_seconds"] is None, "unknown start time"
    assert "compiler remains" in status_render.render(document), "show the fault"


def test_repeated_projection_is_independent(idle: status_snapshot.Snapshot) -> None:
    """A consumer editing nested JSON cannot change the next presentation."""
    sample = dc.replace(
        idle,
        cache=dc.replace(idle.cache, mode="sccache", enabled=True),
        diagnostics=dc.replace(idle.diagnostics, outcomes={"counts": {"hit": 3}}),
    )
    document = status_snapshot.project(sample)
    outcomes = document["cache_outcomes"]
    assert isinstance(outcomes, dict), "the optional section was present"
    counts = outcomes["counts"]
    assert isinstance(counts, dict), "the nested counters were preserved"
    counts.clear()
    fresh = status_snapshot.project(sample)
    assert fresh["cache_outcomes"] == {"counts": {"hit": 3}}, "no nested alias"
    assert "caching through sccache" in status_render.render(fresh), "cache enabled"


def test_guard_observation_preserves_unknown_completeness(
    idle: status_snapshot.Snapshot,
) -> None:
    """An empty or partial cached guard result does not claim complete coverage."""
    for pids in ((), (4321,)):
        cache = dc.replace(idle.cache, strays=pids, stray_source="last_guard_poll")
        document = status_snapshot.project(dc.replace(idle, cache=cache))
        assert document["stray_kache_processes"] == list(pids), "preserve observed PIDs"
        assert document["stray_kache_observation_complete"] is False, "partial sample"
        assert document["stray_kache_observation_source"] == "last_guard_poll", (
            "retain provenance"
        )


def test_missing_guard_observation_is_unavailable(
    idle: status_snapshot.Snapshot,
) -> None:
    """An empty initial cache observation is distinguished from a completed poll."""
    cache = dc.replace(idle.cache, stray_source="unavailable")
    document = status_snapshot.project(dc.replace(idle, cache=cache))
    assert document["stray_kache_observation_source"] == "unavailable", "no poll yet"
    strays = document["stray_kache_processes"]
    assert isinstance(strays, list) and not strays, "no observed processes"


@given(priorities=st.lists(st.sampled_from(tuple(PriorityClass)), max_size=32))
def test_generated_queue_partition_matches_every_priority(
    priorities: list[PriorityClass],
) -> None:
    """The projected queue counts partition every recorded request."""
    queued = tuple(
        status_snapshot.Waiting(index, "compile", "/work", 0.0, priority)
        for index, priority in enumerate(priorities)
    )
    document = status_snapshot.project(dc.replace(_idle_snapshot(), queued=queued))
    emitted_queue = typ.cast("list[dict[str, object]]", document["queued"])
    admission = document["admission"]
    assert isinstance(admission, dict), "admission section is present"
    gating = sum(priority == PriorityClass.GATING for priority in priorities)
    ordinary = len(priorities) - gating
    assert admission["queued_gating"] == gating, "count gating requests"
    assert admission["queued_ordinary"] == ordinary, "count ordinary requests"
    assert admission["queued_gating"] + admission["queued_ordinary"] == len(
        emitted_queue
    ), "counts cover the emitted queue"


@dc.dataclass(frozen=True, slots=True)
class ProjectionTiming:
    """Generated time inputs for one status projection."""

    now: float
    waiting: float
    admitted: float | None
    next_delta: float
    cooling_delta: float
    opens_in: float | None


@st.composite
def projection_timings(draw: st.DrawFn) -> ProjectionTiming:
    """Draw finite times and non-negative elapsed or opening durations."""
    finite = st.floats(-10_000, 10_000, allow_nan=False, allow_infinity=False)
    duration = st.floats(0, 10_000, allow_nan=False, allow_infinity=False)
    return ProjectionTiming(
        now=draw(finite),
        waiting=draw(duration),
        admitted=draw(st.one_of(st.none(), duration)),
        next_delta=draw(finite),
        cooling_delta=draw(finite),
        opens_in=draw(st.one_of(st.none(), duration)),
    )


def _timed_snapshot(timing: ProjectionTiming) -> status_snapshot.Snapshot:
    """Capture queue and compiler start times against the generated clock."""
    recovery = RecoverySnapshot(
        timing.now,
        State(
            next_action=timing.now + timing.next_delta,
            cooling=timing.now + timing.cooling_delta,
        ),
        Outlook(automatic=True, opens_in=timing.opens_in, pending=True),
    )
    return dc.replace(
        _idle_snapshot(),
        recovery=recovery,
        queued=(
            status_snapshot.Waiting(
                1,
                "compile",
                "/work",
                timing.now - timing.waiting,
                PriorityClass.ORDINARY,
            ),
        ),
        groups=(
            status_snapshot.Compiler(
                group="g1",
                state="running",
                cached=False,
                metadata_available=True,
                label="compile",
                directory="/work",
                admitted=(
                    None if timing.admitted is None else timing.now - timing.admitted
                ),
            ),
        ),
    )


@given(timing=projection_timings())
@example(timing=ProjectionTiming(1.0, 0.15, 0.15, 0.0005, 0.0005, None))
def test_generated_durations_are_nonnegative_and_none_preserving(
    timing: ProjectionTiming,
) -> None:
    """Projected durations clamp elapsed values and keep unknown starts null."""
    sample = _timed_snapshot(timing)
    recovery = sample.recovery
    document = status_snapshot.project(sample)
    recovery_document = typ.cast("dict[str, object]", document["cache_recovery"])
    queued_document = typ.cast("list[dict[str, object]]", document["queued"])[0]
    group_document = typ.cast("list[dict[str, object]]", document["groups"])[0]
    assert isinstance(recovery_document, dict), "recovery section is present"
    assert isinstance(queued_document, dict), "queue entry is present"
    assert isinstance(group_document, dict), "group entry is present"
    retry = typ.cast("float", recovery_document["retry_in"])
    cooling = typ.cast("float", recovery_document["cooling_for"])
    wait = typ.cast("float", queued_document["waiting_seconds"])
    running = group_document["running_seconds"]
    opening = typ.cast("float | None", recovery_document["opens_in"])
    # Elapsed times round from the captured timestamps, which may have lost
    # precision when the original durations were added to the clock.
    deadline = recovery.state.next_action
    cooldown = recovery.state.cooling
    arrived = sample.queued[0].arrived
    admitted = sample.groups[0].admitted
    assert retry == round(max(0.0, deadline - timing.now), 3) and retry >= 0, (
        "retry clamp"
    )
    assert cooling == round(max(0.0, cooldown - timing.now), 3) and cooling >= 0, (
        "cooldown"
    )
    assert wait == round(timing.now - arrived, 1) and wait >= 0, (
        "queue duration precision"
    )
    assert (
        running is None
        if admitted is None
        else running == round(timing.now - admitted, 1)
    ), "unknown group start remains null"
    assert (
        opening is None
        if timing.opens_in is None
        else opening == round(timing.opens_in, 3)
    ), "unknown recovery opening remains null"


@given(
    priorities=st.lists(st.sampled_from(tuple(PriorityClass)), max_size=12),
    outcome_values=st.lists(st.integers(-100, 100), max_size=8),
)
def test_generated_repeated_projections_do_not_share_mutable_containers(
    priorities: list[PriorityClass],
    outcome_values: list[int],
) -> None:
    """Mutating one generated projection leaves the next report intact."""
    queued = tuple(
        status_snapshot.Waiting(index, "compile", "/work", 0.0, priority)
        for index, priority in enumerate(priorities)
    )
    sample = dc.replace(
        _idle_snapshot(),
        queued=queued,
        groups=(
            status_snapshot.Compiler(
                group="g1",
                state="running",
                cached=False,
                metadata_available=True,
                label="compile",
                directory="/work",
                admitted=0.0,
            ),
        ),
        cache=dc.replace(_idle_snapshot().cache, strays=(1234,)),
        diagnostics=dc.replace(
            _idle_snapshot().diagnostics,
            outcomes={"values": outcome_values, "nested": {"rows": [1]}},
            retention={"rows": len(outcome_values), "nested": {"pids": [1234]}},
        ),
    )
    first = status_snapshot.project(sample)
    second = status_snapshot.project(sample)
    assert _mutable_container_ids(first).isdisjoint(_mutable_container_ids(second)), (
        "every nested mutable container belongs to one projection"
    )
    first_queue = typ.cast("list[dict[str, object]]", first["queued"])
    first_groups = typ.cast("list[dict[str, object]]", first["groups"])
    first_descriptors = typ.cast("dict[str, int | None]", first["descriptors"])
    first_recovery = typ.cast("dict[str, object]", first["cache_recovery"])
    first_outcomes = typ.cast("dict[str, object]", first["cache_outcomes"])
    first_retention = typ.cast("dict[str, object]", first["retention"])
    first_queue.clear()
    first_groups.clear()
    first_descriptors.clear()
    first_recovery["phase"] = "mutated"
    typ.cast("list[int]", first_outcomes["values"]).clear()
    first_retention["rows"] = -1
    second_queue = typ.cast("list[dict[str, object]]", second["queued"])
    second_groups = typ.cast("list[dict[str, object]]", second["groups"])
    second_recovery = typ.cast("dict[str, object]", second["cache_recovery"])
    second_outcomes = typ.cast("dict[str, object]", second["cache_outcomes"])
    second_retention = typ.cast("dict[str, object]", second["retention"])
    assert len(second_queue) == len(priorities), "queue list is independent"
    assert len(second_groups) == 1, "group list is independent"
    assert second["descriptors"], "descriptor map is independent"
    assert second_recovery["phase"] == State().phase, "recovery mapping is rebuilt"
    assert second_outcomes["values"] == outcome_values, "outcomes are deep copied"
    assert second_retention == sample.diagnostics.retention, "retention is deep copied"


def test_fractional_visible_root_wait_uses_the_captured_instant() -> None:
    """The recovery projection preserves subsecond visible-root wait time."""
    snapshot = RecoverySnapshot(
        10.125,
        State(roots_since=9.0004),
        Outlook(automatic=True, opens_in=None, pending=True),
    )
    document = status_snapshot.recovery_document(snapshot)
    assert document["roots_waited"] == pytest.approx(1.125), (
        "round root wait to milliseconds"
    )


def _mutable_container_ids(value: object) -> set[int]:
    """Collect every mutable container, including nested diagnostic payloads."""
    match value:
        case dict():
            children = value.values()
        case list():
            children = value
        case _:
            return set()
    identities = {id(value)}
    for child in children:
        identities.update(_mutable_container_ids(child))
    return identities
