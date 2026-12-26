"""Status projection from application values without any live collaborators."""

import dataclasses as dc
import json

import pytest
from buildlimits.recovery_policy import State

from buildlimits import status_render
from buildlimits.admission_state import Counts
from buildlimits.priority_policy import PriorityClass
from buildlimits.recovery_outlook import Outlook, RecoverySnapshot
from buildlimits.status_snapshot import (
    Cache,
    Compiler,
    Pool,
    Snapshot,
    Waiting,
    project,
)


@pytest.fixture
def idle() -> Snapshot:
    """Supply an idle local pool with unavailable descriptor enumeration."""
    return Snapshot(
        pool=Pool(counts=Counts(0, 0, 0, 0, 0, 1, 0), device=None, backend="local"),
        cache=Cache(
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
        healthy=True,
        closing=False,
        restarting=False,
        stop_stage="none",
        health_reason=None,
        queued=(),
        groups=(),
        descriptors={"open": None, "sampling_errno": 13},
    )


def test_local_status_preserves_unknown_and_absent_sections(idle: Snapshot) -> None:
    """Unknown resource usage must survive JSON without a synthetic zero."""
    document = json.loads(json.dumps(project(idle)))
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
    idle: Snapshot, *, pending: bool, expected: str
) -> None:
    """The same full ledger can require an operator or have recovery pending."""
    sample = dc.replace(
        idle,
        pool=Pool(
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
            Compiler(
                group="g1",
                state="server-drain",
                cached=True,
                metadata_available=False,
                label=None,
                directory=None,
                admitted=None,
            ),
        ),
        queued=(Waiting(2, "compile", "/work", 7.0, PriorityClass.GATING),),
    )
    document = json.loads(json.dumps(project(sample)))
    assert document["pool_scope"] == "shared", "the device coordinates clients"
    assert document["admission"]["state"] == expected, "use the sampled outlook"
    assert document["cache_recovery"]["retry_in"] == pytest.approx(
        2.5 if pending else 0
    ), "one monotonic sample"
    assert document["queued"][0]["waiting_seconds"] == 3, "use the same instant"
    assert document["groups"][0]["running_seconds"] is None, "unknown start time"
    assert "compiler remains" in status_render.render(document), "show the fault"


def test_repeated_projection_is_independent(idle: Snapshot) -> None:
    """A consumer editing nested JSON cannot change the next presentation."""
    sample = dc.replace(
        idle,
        cache=dc.replace(idle.cache, mode="sccache", enabled=True),
        outcomes={"counts": {"hit": 3}},
    )
    document = project(sample)
    outcomes = document["cache_outcomes"]
    assert isinstance(outcomes, dict), "the optional section was present"
    counts = outcomes["counts"]
    assert isinstance(counts, dict), "the nested counters were preserved"
    counts.clear()
    fresh = project(sample)
    assert fresh["cache_outcomes"] == {"counts": {"hit": 3}}, "no nested alias"
    assert "caching through sccache" in status_render.render(fresh), "cache enabled"
