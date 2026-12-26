"""Opt-in systemd acceptance for attributed and recovered sccache work.

It validates server_drain and cache recovery against real user-systemd scopes,
processes and jobserver tokens through the opt-in harness.
"""

import collections.abc as cabc
import json
from pathlib import Path

import pytest
import test_cache_recovery_systemd_readiness_steps as readiness_steps
from cache_recovery_systemd_world import RecoveryWorld
from pytest_bdd import given, scenarios, then, when
from systemd_harness import kill_group, systemd_user_marks, wait_for

# The busy-host scenario waits out one stop retry (30 s of backoff) before the
# cache can stop, so the default 30 s bound is too short for it.
pytestmark = [
    pytest.mark.usefixtures("recovery_world"),
    *systemd_user_marks("needs a systemd user manager and busctl"),
    pytest.mark.timeout(180),
]

# pytest-bdd scopes step fixtures to the module where their decorators run.
# Register the helper function here because this module owns that scenario.
admission_readiness_restored = then("admission readiness is restored")(
    readiness_steps.admission_readiness_restored
)

scenarios("features/cache_recovery_on_systemd.feature")


@pytest.fixture(params=["local", "guildmaster"])
def recovery_world(request: pytest.FixtureRequest) -> cabc.Iterator[RecoveryWorld]:
    """Provide a scenario's world and release everything it owned."""
    world = RecoveryWorld(request.param)
    try:
        yield world
    finally:
        world.close()


@given("a supervisor with 2 slots composing builds with sccache")
def _supervisor(recovery_world: RecoveryWorld) -> None:
    """Start the isolated supervisor with its ready managed cache."""
    recovery_world.harness.start()


@given("a fixture jobserver the managed cache waits on before it spawns a compiler")
def _jobserver(recovery_world: RecoveryWorld) -> None:
    """Record the fixture contract the scenario relies on before any build runs.

    Each build brings its own jobserver device, created by the world that
    starts it, so this step proves the two preconditions those devices need:
    the cache is composed with compilations, and the pool is untouched, so
    every later deficit can only come from admission.
    """
    harness = recovery_world.harness
    assert harness.status()["caching"], "the managed cache is ready to compose"
    assert harness.free_tokens() == harness.slots, (
        "no build has been admitted yet, so the pool is at capacity"
    )


@when("two cached builds wait for a compiler slot before any compiler spawns")
def _two_waiting(recovery_world: RecoveryWorld) -> None:
    """Admit both slots' worth of builds, each blocked before it spawns."""
    recovery_world.start_waiting_build()
    recovery_world.start_waiting_build()
    harness = recovery_world.harness
    assert wait_for(lambda: harness.status()["held"] == 2), harness.journal()
    assert harness.free_tokens() == 0, "both tokens are lent to waited builds"


@when("both builds are killed while they wait")
def _both_killed(recovery_world: RecoveryWorld) -> None:
    """Kill each waited build's whole session, as an interruption would."""
    for process in tuple(recovery_world.processes):
        assert process.poll() is None, "a waited build is alive before the kill"
        recovery_world.cancelled.append(process)
        kill_group(process)
        assert process.wait(timeout=30) == -9, "the adapter was killed, not asked"


@then("both tokens return once no compiler is visible")
def _returned_by_attribution(recovery_world: RecoveryWorld) -> None:
    """Release both tokens once the cache shows no compiler tree for them."""
    harness = recovery_world.harness
    assert wait_for(lambda: harness.status()["held"] == 0, timeout=30), (
        harness.journal()
    )
    assert harness.free_tokens() == harness.slots, "the pool is whole again"
    assert not harness.drain_fault(), "attribution cleared the retained-work fault"
    assert harness.server_children() == 0, "no compiler tree remains"


@when(
    "a cached build waits for a compiler slot before any compiler spawns, "
    "with a blocked compiler"
)
def _blocking_build(recovery_world: RecoveryWorld) -> None:
    """Admit one build whose server-side compiler will stay running."""
    recovery_world.start_waiting_build("sleep 300")


@when("the jobserver releases the slot so the cache starts the compiler")
def _release_slot(recovery_world: RecoveryWorld) -> None:
    """Hand the accepted request its slot and wait for the visible compiler."""
    recovery_world.release_jobserver()
    harness = recovery_world.harness
    assert wait_for(lambda: harness.server_children() >= 1, timeout=30), (
        harness.journal()
    )


@when("the build is killed while its compiler runs")
def _killed_while_running(recovery_world: RecoveryWorld) -> None:
    """Kill the client while its server-side compiler remains visible."""
    build = recovery_world.processes[0]
    recovery_world.cancelled.append(build)
    kill_group(build)
    assert build.wait(timeout=30) == -9, "the adapter was killed, not asked"
    assert recovery_world.harness.server_children() >= 1, (
        "the server-side compiler outlives its client"
    )


@then("the killed build's token stays held for the visible compiler")
def _retained_for_visible_work(recovery_world: RecoveryWorld) -> None:
    """Keep the token while the orphaned compiler is still visible."""
    harness = recovery_world.harness
    assert wait_for(lambda: harness.status()["held"] == 1, timeout=30), (
        harness.journal()
    )
    assert wait_for(
        lambda: "retained detached work" in harness.drain_fault(), timeout=30
    ), harness.journal()
    status = harness.status()
    assert status["drain_fault_kind"] == "live_work", status
    assert harness.server_children() >= 1, "the visible tree is the retained work"
    assert harness.free_tokens() == harness.slots - 1, "the other token is free"


@when("the operator recovers the shared admission and waits for it")
def _recover(recovery_world: RecoveryWorld) -> None:
    """Run the operator's own command against this isolated supervisor."""
    recovery_world.recover()


@then("the recovery completes and frees the held token")
def _recovered(recovery_world: RecoveryWorld) -> None:
    """Require the operator's own transaction to end and clear the fault."""
    result = recovery_world.recovered
    assert result is not None, "the operator command must have run"
    assert result.returncode == 0, (result.stdout, result.stderr)
    harness = recovery_world.harness
    assert not harness.drain_fault(), "the retained-work fault is cleared"
    assert harness.status()["held"] == 0, "the verified stop returned the token"


@then("the cache was restarted after its accounting")
def _cache_restarted(recovery_world: RecoveryWorld) -> None:
    """Check the transaction restarted the cache and conserved every token."""
    harness = recovery_world.harness
    assert wait_for(lambda: harness.status()["caching"], timeout=60), harness.journal()
    assert wait_for(recovery_world.cache_active, timeout=30), (
        "the cache unit the transaction restarted is active"
    )
    assert wait_for(
        lambda: harness.status()["held"] == 0 and harness.free_tokens() == harness.slots
    ), harness.journal()


@then("the cache refuses to start again while the restart barrier is present")
def _barrier_blocks_start(recovery_world: RecoveryWorld) -> None:
    """Check the barrier the role template installs really does stop a start."""
    marker = recovery_world.harness.runtime / "cache-recovery"
    marker.write_text("recovering\n", encoding="ascii")
    try:
        recovery_world.stop_cache()
        recovery_world.start_cache()
        assert not recovery_world.cache_active(), (
            "a start under the barrier must be skipped, not honoured"
        )
    finally:
        marker.unlink(missing_ok=True)
        recovery_world.start_cache()
    assert wait_for(recovery_world.cache_active, timeout=30), (
        "with the barrier gone the cache starts normally again"
    )
    print(
        "issue84 recovery evidence: "
        + json.dumps(
            {
                "cancelled": len(recovery_world.cancelled),
                "release_exit": (
                    recovery_world.recovered.returncode
                    if recovery_world.recovered
                    else None
                ),
                "held_after": recovery_world.harness.status()["held"],
                "pool_after": recovery_world.harness.free_tokens(),
                "capacity": recovery_world.harness.status()["capacity"],
            },
            sort_keys=True,
        )
    )


def test_waiting_owner_cannot_absorb_an_orphan(
    recovery_world: RecoveryWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second client owns no compiler while blocked on its jobserver."""
    harness = recovery_world.harness
    observed = harness.runtime / "owner-poll"
    start_cached = harness._start_cached

    def observe_poll(argv: list[str]) -> None:
        """Install the observer in this fixture supervisor alone."""
        probe = Path(__file__).with_name("fixtures") / "observe_owner_poll.py"
        waiting = harness.work / "jobserver-1.waiting"
        argv[-1] = (
            f"import runpy; runpy.run_path({str(probe)!r})['observe']("
            f"{str(waiting)!r}, {str(observed)!r}, "
            f"{str(harness.runtime / 'supervisor.toml')!r})"
        )
        start_cached(argv)

    monkeypatch.setattr(harness, "_start_cached", observe_poll)
    harness.start()
    _blocking_build(recovery_world)
    _release_slot(recovery_world)
    _killed_while_running(recovery_world)
    assert wait_for(lambda: harness.status()["admission"]["server_drain"] == 1), (
        harness.journal()
    )

    second = recovery_world.start_waiting_build("sleep 300")
    # The observer takes its reading after acceptance and before spawn.
    assert wait_for(observed.exists), harness.journal()
    assert harness.server_children() == 1, harness.journal()
    assert harness.status()["held"] == 2, harness.journal()
    recovery_world.release_jobserver(1)
    assert wait_for(lambda: harness.server_children() == 2), harness.journal()
    recovery_world.cancelled.append(second)
    kill_group(second)
    assert second.wait(timeout=30) == -9, "the second client was cancelled"
    assert wait_for(lambda: harness.status()["admission"]["server_drain"] == 2), (
        harness.journal()
    )
    assert harness.free_tokens() == 0, "both visible orphans need cover"
