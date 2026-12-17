"""Pin which Cargo phase holds ``.package-cache`` around a compiler probe.

Issue #115: RFC 0003 assumed Cargo holds the host-wide package-cache lock while
it waits on a rustc probe. Cargo 1.100.1 does, but only for one ``rustc -vV``
that resolution issues once it has to resolve afresh. These tests park every
probe of a real Cargo against a loopback registry and sample the lock at each
one, so a Cargo release that moves the lock is noticed here rather than in a
stalled build.
"""

import contextlib
import functools
import os
import shutil
import typing as typ
from pathlib import Path

import pytest
from package_cache_probe_gate import sample_locks
from package_cache_registry import LoopbackRegistry
from package_cache_scenario import (
    CargoInvocation,
    CargoWorld,
    SampledProbe,
    create_world,
    gated_cargo,
    install_gate,
    park_probes,
)
from package_cache_timing import HOST_TIMING
from rustc_query_host_support import ESTATE_RUSTFLAGS

if typ.TYPE_CHECKING:
    import collections.abc as cabc

pytestmark = pytest.mark.timeout(300)

SUBCOMMANDS = {
    "metadata": ("metadata", "--format-version", "1"),
    "fetch": ("fetch",),
    "check": ("check",),
}
"""Commands that resolve, download and probe, in increasing depth."""


@pytest.fixture
def cargo_path() -> Path:
    """Skip when the host has no Cargo to observe."""
    cargo = shutil.which("cargo")
    if cargo is None or shutil.which("rustc") is None:
        pytest.skip("Cargo and rustc are required to observe the package-cache lock")
    return Path(cargo)


@pytest.fixture
def world(tmp_path: Path, cargo_path: Path) -> cabc.Iterator[CargoWorld]:
    """Provide an isolated Cargo home served by a loopback registry."""
    with LoopbackRegistry(tmp_path / "registry") as registry:
        yield create_world(tmp_path / "world", registry, cargo_path, os.environ)


class _Run(typ.NamedTuple):
    """The probes one Cargo command parked and everything it finally printed."""

    probes: list[SampledProbe]
    stderr: str


def _run_cargo(world: CargoWorld, cargo_path: Path, name: str, manifest: Path) -> _Run:
    """Run one Cargo command to completion and return its probes and stderr.

    The stderr is the finished command's. A snapshot taken when a probe parks
    can predate the background reader recording a message Cargo had already
    written, so probes no longer carry one.

    Returns
    -------
    _Run
        The parked probes, in arrival order, and the final captured stderr.
    """
    gate = install_gate(world)
    invocation = CargoInvocation(
        cargo=str(cargo_path),
        subcommand=SUBCOMMANDS[name],
        manifest=manifest,
        extra_environment={"RUSTFLAGS": ESTATE_RUSTFLAGS},
    )
    with contextlib.ExitStack() as owned:
        observed = gated_cargo(owned, world, gate, invocation)
        probes = park_probes(
            observed,
            gate,
            functools.partial(sample_locks, world.cargo_home),
            timing=HOST_TIMING,
        )
        result = observed.finish(60)
    assert result.status == 0, result.stderr
    return _Run(probes, result.stderr)


def _queries(probes: list[SampledProbe]) -> list[SampledProbe]:
    """Keep the version and target-information probes, dropping real compiles.

    Compiles hold ``.package-cache-mutate`` shared, so only the queries are
    compared against that lock.

    Returns
    -------
    list[SampledProbe]
        The probes the admission exemption concerns.
    """
    return [
        sampled
        for sampled in probes
        if sampled.probe.is_version_query or sampled.probe.is_target_info_query
    ]


@pytest.mark.parametrize("name", SUBCOMMANDS)
def test_fresh_resolution_runs_one_version_probe_under_the_lock(
    world: CargoWorld, cargo_path: Path, name: str
) -> None:
    """Without a ``Cargo.lock`` exactly one bare ``rustc -vV`` holds the lock."""
    run = _run_cargo(world, cargo_path, name, world.unresolved)
    probes = run.probes
    held = [sampled for sampled in probes if sampled.locks.package_cache_held]
    assert [sampled.probe.argv[1:] for sampled in held] == [("-vV",)], probes
    assert "index" in run.stderr, "resolution updated the registry index"
    assert not any(s.locks.package_cache_mutate_held for s in _queries(probes)), (
        "no query probe sits inside .package-cache-mutate"
    )


@pytest.mark.parametrize("name", SUBCOMMANDS)
def test_target_information_probe_never_holds_the_lock(
    world: CargoWorld, cargo_path: Path, name: str
) -> None:
    """The ``___`` probe that carries estate flags runs outside the lock."""
    probes = _run_cargo(world, cargo_path, name, world.unresolved).probes
    target_info = [s for s in probes if s.probe.is_target_info_query]
    assert target_info, "Cargo asked for target information"
    assert all("-Clink-arg=-fuse-ld=mold" in s.probe.argv for s in target_info), (
        "the probe carried the estate's RUSTFLAGS"
    )
    assert not any(s.locks.package_cache_held for s in target_info), (
        "target information is queried outside the package-cache lock"
    )


@pytest.mark.parametrize("name", SUBCOMMANDS)
def test_locked_project_runs_no_probe_under_the_lock(
    world: CargoWorld, cargo_path: Path, name: str
) -> None:
    """With a current ``Cargo.lock`` no probe holds either package lock."""
    probes = _run_cargo(world, cargo_path, name, world.locked).probes
    assert _queries(probes), "Cargo still probes the compiler"
    assert not any(s.locks.package_cache_held for s in probes), probes
    assert not any(s.locks.package_cache_mutate_held for s in _queries(probes)), probes
