"""Status projection from application values without any live collaborators."""

import dataclasses as dc
import json

import pytest

from buildlimits import status_render, status_snapshot
from buildlimits.admission_state import Counts
from buildlimits.priority_policy import PriorityClass
from buildlimits.recovery_outlook import Outlook, RecoverySnapshot
from buildlimits.recovery_policy import State


@pytest.fixture
def idle() -> status_snapshot.Snapshot:
    """Supply an idle local pool with unavailable descriptor enumeration."""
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
    assert document["pool_scope"] == "supervisor", "local admission has one owner"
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
    assert document["pool_scope"] == "shared", "the device coordinates clients"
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
