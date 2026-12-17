"""Drive the package-cache knock-on scenario against a held supervisor pool.

One real Cargo (the *holder*) is parked inside the probe that runs while it
owns ``.package-cache``. With every compile token held, a second, unrelated
Cargo (the *waiter*) is started and blocks on the lock. The holder's probe is
then released through the adapter. If the adapter queues the probe, the waiter
is stuck behind the compile queue; if the adapter exempts it, both finish while
the pool is still full (issue #115).
"""

import dataclasses as dc
import threading
import typing as typ

from package_cache_scenario import (
    TOOLCHAIN_VARIABLE,
    CargoInvocation,
    CargoWorld,
    Clock,
    make_gate,
    park_probes,
    start_cargo,
    stderr_text,
    strip_inherited_settings,
)
from rustc_query_host_checks import finish_barriers, require
from rustc_query_host_support import (
    ESTATE_RUSTFLAGS,
    ObservedProcess,
    ProcessResult,
    cargo_environment,
    hold_pool,
)
from systemd_harness import Harness, wait_for

if typ.TYPE_CHECKING:
    import contextlib
    from pathlib import Path

    from package_cache_probe_gate import ParkedProbe, ProbeGate

LOCK_WAIT_MARKER = "waiting for file lock on package cache"
"""Cargo's own words when it blocks on ``.package-cache``."""
PARK_SECONDS = 60
FINISH_SECONDS = 90

_CONTROL_SOURCE = """#!{python}
import os
import sys
from pathlib import Path

from buildlimits.adapter import run
from buildlimits.adapter_invocation import Invocation
from buildlimits.toolchain_env import toolchain_environment

argv = sys.argv[1:]
env = toolchain_environment(argv, os.environ, str(Path.cwd()))
sys.exit(run(Invocation(argv, True, env)))
"""


@dc.dataclass(frozen=True, slots=True)
class Rig:
    """The running supervisor, Cargo world and gate one scenario shares."""

    owned: contextlib.ExitStack
    harness: Harness
    world: CargoWorld
    gate: ProbeGate
    environment: dict[str, str]
    clock: Clock
    """Monotonic seconds; every timing in the scenario reads this one clock."""


@dc.dataclass(frozen=True, slots=True)
class KnockOn:
    """What the two Cargo processes did while the pool stayed full."""

    held_probe: ParkedProbe
    both_finished_while_pool_held: bool
    pool_status: dict[str, typ.Any]
    holder: ProcessResult
    waiter: ProcessResult
    waiter_exit_seconds: float
    """Release to the waiter's exit: an upper bound on its remaining lock wait.

    The interval starts when the holder's probe is released, after the waiter
    has already reported that it is blocked, so it excludes the wait before the
    release and is not the total lock wait. The clock stops when the process
    exits, independently of when anything collects its result. The waiter still
    fetches after it takes the lock, so even the remaining wait is only bounded
    from above.
    """


class _Waitable(typ.Protocol):
    """Anything with a blocking ``wait``, as a ``Popen`` has."""

    def wait(self) -> int:
        """Block until the process exits and return its status."""
        ...


class ExitClock:
    """Record when a process exits, whatever else is slow to look.

    ``ObservedProcess.finish`` reads the clock after the process exits, after
    its stderr reader joins and, in a sequence of ``finish`` calls, after the
    earlier ones return. A waiter's duration taken there carries all of that
    delay. A thread parked in ``wait`` stamps the exit as it happens.
    """

    def __init__(self, process: _Waitable, clock: Clock) -> None:
        """Hold ``process`` and the ``clock`` that stamps its exit.

        Construction starts nothing; call :meth:`start`.
        """
        self._process = process
        self._clock = clock
        self._ended = 0.0
        self._exited = threading.Event()

    def start(self) -> typ.Self:
        """Park a thread in ``wait`` so the exit is stamped as it happens.

        Returns
        -------
        ExitClock
            This clock, already watching the process.
        """
        threading.Thread(target=self._wait, daemon=True).start()
        return self

    def _wait(self) -> None:
        """Stamp the clock's time at which the process exits."""
        self._process.wait()
        self._ended = self._clock()
        self._exited.set()

    def ended_at(self, timeout: float) -> float:
        """Return the monotonic time the process exited.

        Parameters
        ----------
        timeout : float
            Longest to wait for the exit, in seconds.

        Returns
        -------
        float
            The clock's time stamped when the process exited.

        Raises
        ------
        RuntimeError
            If the process has not exited within ``timeout``.
        """
        if not self._exited.wait(timeout):
            msg = "the process had not exited when its exit time was read"
            raise RuntimeError(msg)
        return self._ended


def install_unexempted_adapter(harness: Harness, python: str) -> Path:
    """Write an adapter entry point that admits every probe, as before #31.

    Parameters
    ----------
    harness : Harness
        Supplies the work directory.
    python : str
        Interpreter written into the script's shebang.

    Returns
    -------
    Path
        An executable that sends its argv through compile admission without
        consulting the query exemption.
    """
    script = harness.work / "admit-everything"
    script.write_text(_CONTROL_SOURCE.format(python=python))
    script.chmod(0o755)
    return script


def build_rig(  # ruff: ignore[too-many-arguments, too-many-positional-arguments]  # one argument per collaborator the rig wires together; pylint: disable=too-many-arguments,too-many-positional-arguments
    owned: contextlib.ExitStack,
    harness: Harness,
    world: CargoWorld,
    target: Path,
    clock: Clock,
) -> Rig:
    """Wire Cargo's compiler wrapper to the gate, then to ``target``.

    Parameters
    ----------
    owned : ExitStack
        Owns every process the scenario starts.
    harness : Harness
        The running one-slot supervisor.
    world : CargoWorld
        The isolated Cargo home, registry and two crates.
    target : Path
        The executable each released probe runs: the shipped adapter, or the
        unexempted control.
    clock : Callable[[], float]
        A monotonic clock, in seconds, for every timing the scenario takes.

    Returns
    -------
    Rig
        The shared scenario state.
    """
    gate = make_gate(world)
    # ``cargo_environment`` drops the toolchain choice. Take the world's, so the
    # measured commands run the Cargo that prepared the world.
    toolchain = {
        name: value
        for name, value in world.environment.items()
        if name == TOOLCHAIN_VARIABLE
    }
    environment = strip_inherited_settings(
        cargo_environment(
            harness,
            gate.script,
            harness.work / "unused-timing.jsonl",
            extra={
                "CARGO_HOME": str(world.cargo_home),
                "RUSTFLAGS": ESTATE_RUSTFLAGS,
                "PROBE_GATE_TARGET": str(target),
            }
            | toolchain,
        )
    )
    return Rig(owned, harness, world, gate, environment, clock)


def _cargo(
    rig: Rig,
    subcommand: tuple[str, ...],
    manifest: Path,
    *,
    is_gated: bool = True,
) -> ObservedProcess:
    """Start Cargo, with or without the gated compiler wrapper.

    Returns
    -------
    ObservedProcess
        The running command.
    """
    environment = {
        name: value
        for name, value in rig.environment.items()
        if is_gated or name != "RUSTC_WRAPPER"
    }
    invocation = CargoInvocation("cargo", subcommand, manifest)
    return start_cargo(rig.owned, rig.world, environment, invocation)


def park_lock_holder(rig: Rig) -> tuple[ObservedProcess, ParkedProbe]:
    """Start the first Cargo and park it inside the probe run under the lock.

    Returns
    -------
    tuple[ObservedProcess, ParkedProbe]
        The holder and its still-parked probe.
    """
    holder = _cargo(rig, ("metadata", "--format-version", "1"), rig.world.unresolved)
    probes = park_probes(
        holder,
        rig.gate,
        rig.world.cargo_home,
        clock=rig.clock,
        until=lambda probe: probe.package_cache_held,
    )
    require(
        condition=bool(probes) and probes[-1].package_cache_held,
        message=f"no probe parked under the lock: {probes}\n{stderr_text(holder)}",
    )
    return holder, probes[-1]


def start_blocked_waiter(rig: Rig) -> ObservedProcess:
    """Start an unrelated Cargo with no wrapper and wait until it blocks.

    Returns
    -------
    ObservedProcess
        A ``cargo fetch`` blocked on ``.package-cache``.
    """
    waiter = _cargo(rig, ("fetch",), rig.world.locked, is_gated=False)
    require(
        condition=wait_for(
            lambda: LOCK_WAIT_MARKER in stderr_text(waiter).casefold(), PARK_SECONDS
        ),
        message=f"the waiter never blocked on the lock:\n{stderr_text(waiter)}",
    )
    return waiter


def _drain(
    commands: tuple[ObservedProcess, ObservedProcess],
    barriers: list[typ.Any],
) -> tuple[ProcessResult, ProcessResult]:
    """Finish both commands in order, then let the pool's barriers end.

    Returns
    -------
    tuple[ProcessResult, ProcessResult]
        The results, in the order the commands were given.
    """
    results = tuple(command.finish(FINISH_SECONDS) for command in commands)
    finish_barriers(barriers)
    return results[0], results[1]


@dc.dataclass(frozen=True, slots=True)
class Staged:
    """The scenario once the pool is held and the waiter is blocked."""

    holder: ObservedProcess
    held_probe: ParkedProbe
    waiter: ObservedProcess
    release: Path
    barriers: list[typ.Any]


def stage_knock_on(rig: Rig) -> Staged:
    """Park the holder, fill the pool and block the waiter on the lock.

    Returns
    -------
    Staged
        Both Cargos and the pool's controls, with the holder's probe still
        parked.
    """
    holder, held_probe = park_lock_holder(rig)
    release, barriers = hold_pool(rig.owned, rig.harness)
    waiter = start_blocked_waiter(rig)
    return Staged(holder, held_probe, waiter, release, barriers)


def run_knock_on(rig: Rig, dwell: float) -> KnockOn:
    """Stage the scenario, release the holder's probe and record what follows.

    Parameters
    ----------
    rig : Rig
        The shared scenario state.
    dwell : float
        Longest to wait, after the probe is released, for both Cargo commands
        to finish with the pool still full.

    Returns
    -------
    KnockOn
        The observations, taken after the pool has been released and drained.
    """
    staged = stage_knock_on(rig)
    waiter_exit = ExitClock(staged.waiter.process, rig.clock).start()
    released_at = rig.clock()
    rig.gate.release(staged.held_probe)
    holder, waiter = staged.holder, staged.waiter
    both_finished = wait_for(
        lambda: holder.process.poll() is not None and waiter.process.poll() is not None,
        dwell,
    )
    pool_status = rig.harness.status()
    staged.release.touch()
    results = _drain((holder, waiter), staged.barriers)
    return KnockOn(
        held_probe=staged.held_probe,
        both_finished_while_pool_held=both_finished,
        pool_status=pool_status,
        holder=results[0],
        waiter=results[1],
        waiter_exit_seconds=waiter_exit.ended_at(FINISH_SECONDS) - released_at,
    )
