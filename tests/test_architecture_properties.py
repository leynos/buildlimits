"""Generate observations and policy modules for the architecture checks.

The recovery decision consumes a recorded host snapshot. The dependency
scanner follows runtime imports while excluding genuine typing guards.
The examples in test_architecture pin individual regressions for both.
"""

import dataclasses as dc
import itertools
import os
import tempfile
import time
from pathlib import Path

import hypothesis as hp
import hypothesis.strategies as st
import pytest
from test_architecture import _graph, _leaks
from test_recovery_starvation import GAUGES, POLICIES, READINGS, STALE_LIMIT_SECONDS

from buildlimits.recovery_starvation import StarvationReading, starvation


@st.composite
def _observations(draw: st.DrawFn) -> StarvationReading:
    """Generate coherent probe readings with varied queue and clock evidence."""
    fault, roots = draw(st.sampled_from(READINGS))
    return StarvationReading(
        cache_mode="sccache",
        policy=draw(st.sampled_from(POLICIES)),
        cooling=draw(st.integers(1, 3600)),
        now=draw(st.integers(0, 7200)),
        counts=draw(st.sampled_from(tuple(GAUGES.values()))),
        fault_kind=fault,
        zero_visible_roots=roots == 0,
        drain_age=draw(st.integers(0, 3600)),
    )


def _eligible(reading: StarvationReading) -> bool:
    """Check policy and queue prerequisites independently of both deadlines."""
    counts = reading.counts
    return (
        reading.policy == "starved"
        and reading.fault_kind == "live_work"
        and counts.server_drain > 0
        and counts.queued > 0
    )


@hp.given(reading=_observations())
def test_replay_depends_only_on_recorded_evidence(reading: StarvationReading) -> None:
    """Vary both deadlines while forbidding live observations during replay."""
    eligible = _eligible(reading)
    detached = reading.zero_visible_roots and reading.counts.cached_moving == 0
    instants = (reading.now, reading.cooling - 1, reading.cooling, reading.cooling + 1)
    ages = (reading.drain_age, STALE_LIMIT_SECONDS - 1, STALE_LIMIT_SECONDS)
    with pytest.MonkeyPatch.context() as host:
        host.setattr(time, "monotonic", lambda: pytest.fail("live clock read"))
        host.setattr(
            type(os.environ),
            "__getitem__",
            lambda _, key: pytest.fail(f"live environment read of {key}"),
        )
        for now, age in itertools.product(instants, ages):
            observed = dc.replace(reading, now=now, drain_age=age)
            decision = starvation(observed)
            assert starvation(observed) == decision, "replay changed the decision"
            proven = detached or age >= STALE_LIMIT_SECONDS
            expected = eligible and now >= reading.cooling and proven
            assert (decision is not None) == expected, (
                f"unexpected trigger at {now=}, {age=}"
            )


@hp.given(
    alias=st.from_regex(r"guard_[a-z]{1,6}", fullmatch=True),
    module_guard=st.booleans(),
    binding=st.sampled_from(("original", "parameter", "rebound")),
    dependency=st.sampled_from(("import os", "from os import getpid")),
)
def test_runtime_guard_resolution(
    alias: str, *, module_guard: bool, binding: str, dependency: str
) -> None:
    """Only shadowed or rebound typing guards can expose the host dependency."""
    origin = "import typing" if module_guard else "from typing import TYPE_CHECKING"
    guard = f"{alias}.TYPE_CHECKING" if module_guard else alias
    lines = [f"{origin} as {alias}", f"if {guard}: import time"]
    if binding == "parameter":
        lines.extend((f"def run({alias}):", f"    if {guard}: {dependency}"))
    else:
        if binding == "rebound":
            lines.append(
                f"import flags as {alias}" if module_guard else f"{alias} = True"
            )
        lines.append(f"if {guard}: {dependency}")
    with tempfile.TemporaryDirectory() as directory:
        package = Path(directory) / "buildlimits"
        package.mkdir()
        (package / "policy.py").write_text("\n".join(lines), encoding="utf-8")
        leaks = _leaks(_graph(package), "buildlimits.policy", set())
    runtime = {"os"} if dependency == "import os" else {"os", "os.getpid"}
    expected = set() if binding == "original" else runtime
    assert leaks == expected, f"unexpected runtime imports in {lines}"
