"""Run real Cargo behind the probe gate and report what each probe saw."""

import dataclasses as dc
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed Cargo argv, no shell.
import sys
import typing as typ

from package_cache_probe_gate import (
    LockSample,
    ParkedProbe,
    ProbeGate,
)
from package_cache_registry import LoopbackRegistry, registry_project
from rustc_query_host_support import (
    CLEAN_COMPILER_ENVIRONMENT,
    ObservedCommand,
    ObservedProcess,
    start_observed,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import contextlib
    from pathlib import Path

    from package_cache_timing import Timing

PROBE_POLL_SECONDS = 0.05
"""Pause between looks for a newly parked probe."""
RUN_SECONDS = 120
"""Longest a gated Cargo command may run before the scenario gives up."""

TOOLCHAIN_VARIABLE = "RUSTUP_TOOLCHAIN"
"""The host's toolchain choice, which every Cargo command here keeps.

With no default toolchain it is all a rustup proxy has to go on, and a proxy
sets it for its children anyway.
"""

INHERITED_CARGO_SETTINGS = (
    "CARGO_HOME",
    "CARGO_TARGET_DIR",
    "CARGO_BUILD_JOBS",
    "CARGO_LOG",
    "CARGO_NET_OFFLINE",
)


_RIG_OWNED_SETTINGS = frozenset({"CARGO_HOME", "CARGO_TARGET_DIR"})
"""Settings the rig sets itself, so they are not the host's to drop."""


def strip_inherited_settings(environment: cabc.Mapping[str, str]) -> dict[str, str]:
    """Drop the host's Cargo settings, keeping the ones the rig chose.

    The preparation step and the measured commands must run under the same
    settings, or a host that exports ``CARGO_NET_OFFLINE`` makes the measured
    ``cargo fetch`` fail for a reason that has nothing to do with the lock.
    ``TOOLCHAIN_VARIABLE`` is not one of the dropped names: both sides keep it,
    so both run the same Cargo.

    Parameters
    ----------
    environment : Mapping[str, str]
        An environment built from the host's, with the rig's own values set.

    Returns
    -------
    dict[str, str]
        The environment without any name in ``INHERITED_CARGO_SETTINGS``,
        except the Cargo home and target directory the rig assigned.

    Examples
    --------
    >>> strip_inherited_settings({"CARGO_NET_OFFLINE": "true", "PATH": "/bin"})
    {'PATH': '/bin'}
    """
    return {
        name: value
        for name, value in environment.items()
        if name not in INHERITED_CARGO_SETTINGS or name in _RIG_OWNED_SETTINGS
    }


@dc.dataclass(frozen=True, slots=True)
class CargoWorld:
    """A private Cargo home wired to a loopback registry, plus two crates."""

    root: Path
    cargo_home: Path
    registry: LoopbackRegistry
    unresolved: Path
    locked: Path
    environment: cabc.Mapping[str, str]
    """The host's environment, minus inherited compiler and Cargo settings.

    It keeps the host's ``TOOLCHAIN_VARIABLE``.
    """


def world_environment(
    host: cabc.Mapping[str, str], root: Path, cargo_home: Path
) -> dict[str, str]:
    """Derive the environment Cargo runs under from the host's.

    Parameters
    ----------
    host : Mapping[str, str]
        The environment to start from; the caller passes ``os.environ``.
    root : Path
        The world's root; the target directory lives under it.
    cargo_home : Path
        The isolated Cargo home.

    Returns
    -------
    dict[str, str]
        ``host`` without any compiler override or inherited Cargo setting, and
        with the isolated Cargo home and target directory set. A toolchain the
        host selects through ``TOOLCHAIN_VARIABLE`` stays selected.
    """
    inherited = {
        name: value
        for name, value in host.items()
        if name not in CLEAN_COMPILER_ENVIRONMENT
        and name not in INHERITED_CARGO_SETTINGS
    }
    return inherited | {
        "CARGO_HOME": str(cargo_home),
        "CARGO_TARGET_DIR": str(root / "target"),
        "CARGO_TERM_COLOR": "never",
    }


def create_world(
    root: Path,
    registry: LoopbackRegistry,
    cargo: Path,
    host_environment: cabc.Mapping[str, str],
) -> CargoWorld:
    """Create an isolated Cargo home and one crate with, one without, a lock file.

    This writes under ``root`` and runs ``cargo generate-lockfile`` once.

    Parameters
    ----------
    root : Path
        Empty directory that owns every file the scenario writes.
    registry : LoopbackRegistry
        The running registry the Cargo home is pointed at.
    cargo : Path
        The Cargo executable used to write the locked crate's ``Cargo.lock``.
    host_environment : Mapping[str, str]
        The environment the world's own is derived from.

    Returns
    -------
    CargoWorld
        Paths and environment for the scenario.
    """
    root.mkdir(exist_ok=True)
    cargo_home = root / "cargo-home"
    registry.configure_cargo_home(cargo_home)
    world = CargoWorld(
        root=root,
        cargo_home=cargo_home,
        registry=registry,
        unresolved=registry_project(root / "unresolved", "unresolved"),
        locked=registry_project(root / "locked", "locked"),
        environment=world_environment(host_environment, root, cargo_home),
    )
    # No compiler wrapper is set, so generating the lock file never reaches the
    # gate or a supervisor: only the scenario's own commands do.
    subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv, no shell.
        [str(cargo), "generate-lockfile", "--manifest-path", str(world.locked)],
        env=world.environment,
        check=True,
        capture_output=True,
        timeout=RUN_SECONDS,
    )
    return world


@dc.dataclass(frozen=True, slots=True)
class CargoInvocation:
    """One Cargo command against one crate."""

    cargo: str
    subcommand: tuple[str, ...]
    manifest: Path
    extra_environment: cabc.Mapping[str, str] = dc.field(default_factory=dict)


def stderr_text(observed: ObservedProcess) -> str:
    """Read what the observed command has printed to stderr so far.

    Returns
    -------
    str
        The captured stderr lines, joined in arrival order.
    """
    return "".join(line for _, line in list(observed.stderr_lines))


@dc.dataclass(frozen=True, slots=True)
class SampledProbe:
    """A parked probe and the locks that were held while it was parked."""

    probe: ParkedProbe
    locks: LockSample


def park_probes(  # ruff: ignore[too-many-parameters]  # one argument per collaborator and the injected timing; pylint: disable=too-many-arguments
    observed: ObservedProcess,
    gate: ProbeGate,
    sample: cabc.Callable[[], LockSample],
    *,
    timing: Timing,
    until: cabc.Callable[[SampledProbe], bool] | None = None,
) -> list[SampledProbe]:
    """Sample and release parked probes until the command ends or ``until`` holds.

    Parameters
    ----------
    observed : ObservedProcess
        The running Cargo command.
    gate : ProbeGate
        The gate Cargo's ``RUSTC_WRAPPER`` points at.
    sample : Callable[[], LockSample]
        Samples Cargo's locks; called once for each probe, while it is parked.
    timing : Timing
        Paces the polling and bounds the loop at ``RUN_SECONDS``.
    until : Callable[[SampledProbe], bool] | None
        Stops the loop *without releasing* the first probe it accepts, so the
        caller can hold that probe parked.

    Returns
    -------
    list[SampledProbe]
        Every probe seen, in arrival order; the last is unreleased when
        ``until`` stopped the loop.
    """
    probes: list[SampledProbe] = []
    deadline = timing.clock() + RUN_SECONDS
    while observed.process.poll() is None and timing.clock() < deadline:
        probe = gate.take_probe()
        if probe is None:
            timing.sleep(PROBE_POLL_SECONDS)
            continue
        sampled = SampledProbe(probe, sample())
        probes.append(sampled)
        if until is not None and until(sampled):
            break
        gate.release(probe)
    return probes


def start_cargo(
    owned: contextlib.ExitStack,
    world: CargoWorld,
    environment: cabc.Mapping[str, str],
    invocation: CargoInvocation,
) -> ObservedProcess:
    """Start one Cargo command with timestamped stderr.

    Returns
    -------
    ObservedProcess
        The running command.
    """
    manifest = invocation.manifest
    name = f"{manifest.parent.name}-{invocation.subcommand[0]}"
    return start_observed(
        owned,
        ObservedCommand(
            argv=[
                invocation.cargo,
                *invocation.subcommand,
                "--manifest-path",
                str(manifest),
            ],
            cwd=manifest.parent,
            environment=environment,
            stdout_path=world.root / f"{name}.out",
        ),
    )


def gated_cargo(
    owned: contextlib.ExitStack,
    world: CargoWorld,
    gate: ProbeGate,
    invocation: CargoInvocation,
) -> ObservedProcess:
    """Start Cargo with every compiler probe routed through the gate.

    Returns
    -------
    ObservedProcess
        The running command with timestamped stderr.
    """
    environment = dict(world.environment) | {"RUSTC_WRAPPER": str(gate.script)}
    environment |= invocation.extra_environment
    return start_cargo(owned, world, environment, invocation)


def install_gate(world: CargoWorld) -> ProbeGate:
    """Install the probe gate beside the world's files.

    Returns
    -------
    ProbeGate
        A gate whose script is ready to be a ``RUSTC_WRAPPER``.
    """
    return ProbeGate.install(world.root / "gate", sys.executable)
