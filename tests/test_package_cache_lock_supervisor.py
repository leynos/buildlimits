"""Measure the package-cache knock-on delay behind a full compile pool.

Issue #115. A Cargo that holds ``.package-cache`` around a ``rustc -vV`` probe
stalls every other Cargo while that probe waits for a token. Each test fills
the one-slot pool, parks the holder inside the probe that runs under the lock,
blocks an unrelated second Cargo on the lock, and releases the probe:

- through an adapter that admits every probe, as before the query exemption
  (#27), the second Cargo stays blocked for as long as the pool stays full;
- through the shipped adapter, both Cargos finish with the pool still full.
"""

import contextlib
import os
import shutil
import sys
import typing as typ
from pathlib import Path

import pytest
from package_cache_control_adapter import install_unexempted_adapter
from package_cache_knock_on import (
    KnockOn,
    build_rig,
    run_knock_on,
)
from package_cache_registry import LoopbackRegistry
from package_cache_scenario import create_world
from package_cache_timing import HOST_TIMING
from systemd_harness import Harness, systemd_user_marks

if typ.TYPE_CHECKING:
    import collections.abc as cabc

pytestmark = [
    *systemd_user_marks("needs a systemd user manager and host Cargo tools"),
    pytest.mark.timeout(600),
]

CONTROL_DWELL_SECONDS = 3.0
"""How long the control watches a blocked waiter before releasing the pool."""
EXEMPT_DWELL_SECONDS = 60.0
"""Ceiling for the shipped adapter; both Cargos normally finish within seconds."""


def _scenario(tmp_path: Path, *, shipped_adapter: bool, dwell: float) -> KnockOn:
    """Run the knock-on scenario through one adapter and return what happened."""
    cargo = shutil.which("cargo")
    if cargo is None:
        pytest.skip("Cargo unavailable; the knock-on scenario needs real Cargo")
    with contextlib.ExitStack() as owned:
        harness = Harness(1)
        owned.callback(harness.close)
        harness.start()
        registry = owned.enter_context(LoopbackRegistry(tmp_path / "registry"))
        world = create_world(tmp_path / "world", registry, Path(cargo), os.environ)
        target = (
            harness.adapter
            if shipped_adapter
            else install_unexempted_adapter(harness, sys.executable)
        )
        return run_knock_on(
            build_rig(owned, harness, world, target, HOST_TIMING), dwell
        )


@pytest.fixture
def record(
    record_property: cabc.Callable[[str, object], None],
) -> cabc.Callable[[str, KnockOn], None]:
    """Attach the measured lock-wait evidence to JUnit output."""

    def attach(prefix: str, outcome: KnockOn) -> None:
        """Record the held probe, the waiter's exit time and the pool state."""
        record_property(f"{prefix}_held_probe", " ".join(outcome.held_probe.argv))
        record_property(
            f"{prefix}_waiter_exit_seconds",
            f"{outcome.waiter_exit_seconds:.3f}",
        )
        status = outcome.pool_status
        record_property(
            f"{prefix}_pool",
            f"held={status['held']} queued={len(status['queued'])}",
        )

    return attach


def test_admitted_probe_blocks_a_second_cargo_behind_the_full_pool(
    tmp_path: Path, record: cabc.Callable[[str, KnockOn], None]
) -> None:
    """Reproduce the knock-on: the waiter stays blocked while the pool is full."""
    outcome = _scenario(tmp_path, shipped_adapter=False, dwell=CONTROL_DWELL_SECONDS)
    record("admitted_probe", outcome)
    status = outcome.pool_status
    assert outcome.held_probe.is_version_query, outcome.held_probe
    assert not outcome.both_finished_while_pool_held, "the waiter was not delayed"
    assert status["queued"], f"the probe should be queued: {status}"
    assert status["held"] == 1, f"the pool should stay full: {status}"
    assert outcome.waiter_exit_seconds >= CONTROL_DWELL_SECONDS, (
        "the waiter, timed to its own exit, outlasted the queue wait"
    )
    assert outcome.holder.status == 0, outcome.holder.stderr
    assert outcome.waiter.status == 0, outcome.waiter.stderr


def test_exempt_probe_leaves_a_second_cargo_unblocked(
    tmp_path: Path, record: cabc.Callable[[str, KnockOn], None]
) -> None:
    """Remove the knock-on: both Cargos finish while every token stays held."""
    outcome = _scenario(tmp_path, shipped_adapter=True, dwell=EXEMPT_DWELL_SECONDS)
    record("exempt_probe", outcome)
    status = outcome.pool_status
    assert outcome.held_probe.is_version_query, outcome.held_probe
    assert outcome.both_finished_while_pool_held, "the waiter stayed blocked"
    assert not status["queued"], f"the probe should not queue: {status}"
    assert status["held"] == 1, f"the pool should stay full: {status}"
    assert outcome.holder.status == 0, outcome.holder.stderr
    assert outcome.waiter.status == 0, outcome.waiter.stderr
