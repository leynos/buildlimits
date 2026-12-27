"""Read-only preflight of the effective user manager for standalone setup.

setup_cli obtains a HostProbe from host_probe before applying files.
manager_limits discovers the user manager and reads its descriptor ceiling;
check_units refuses conflicting fragments and drop-ins across its search path.
Device and socket probes establish the selected backend's prerequisites.
SetupError carries actionable failures back to the CLI without changing units.
"""

import dataclasses as dc
import os
import resource
import stat
import time
import typing as typ
from functools import partial
from pathlib import Path

from buildlimits import bus_properties, systemd
from buildlimits.config import runtime_dir

if typ.TYPE_CHECKING:
    import argparse
    import collections.abc as cabc

    from buildlimits.systemd import Runner


class SetupError(Exception):
    """The host cannot safely use this configuration."""


@dc.dataclass(frozen=True, slots=True)
class HostProbe:
    """Standalone prerequisites sampled before publishing any files."""

    has_controllers: bool
    has_manager_socket: bool
    limits: cabc.Callable[[], tuple[int, list[Path]]]
    device_ready: cabc.Callable[[Path], bool]
    is_socket: cabc.Callable[[Path], bool]


def host_probe(
    env: cabc.Mapping[str, str],
    *,
    controllers: Path = Path("/sys/fs/cgroup/cgroup.controllers"),
    observe: cabc.Callable[[Path], int] = lambda path: path.stat().st_mode,
    access: cabc.Callable[[Path, int], bool] = os.access,
) -> HostProbe:
    """Select the local probes, e.g. the caller's user manager socket.

    Returns
    -------
    HostProbe
        Prerequisites for this invocation.
    """
    private = runtime_dir(env).parent / "systemd/private"
    return HostProbe(
        has_controllers=_kind(controllers, stat.S_ISREG, observe),
        has_manager_socket=_kind(private, stat.S_ISSOCK, observe),
        limits=partial(
            manager_limits,
            runner=systemd.run,
            prlimit=resource.prlimit,
            sleep=time.sleep,
            retry_delays=(0.1, 0.3),
        ),
        device_ready=partial(_device_ready, observe=observe, access=access),
        is_socket=partial(_kind, kind=stat.S_ISSOCK, observe=observe),
    )


def _device_ready(
    path: Path,
    *,
    observe: cabc.Callable[[Path], int] = lambda item: item.stat().st_mode,
    access: cabc.Callable[[Path, int], bool] = os.access,
) -> bool:
    """Check access to a character device, e.g. the Guildmaster pool.

    Returns
    -------
    bool
    """
    return _kind(path, stat.S_ISCHR, observe) and access(path, os.R_OK | os.W_OK)


def _kind(
    path: Path,
    kind: cabc.Callable[[int], bool],
    observe: cabc.Callable[[Path], int],
) -> bool:
    """Classify a resource while preserving actionable inspection failures.

    Returns
    -------
    bool
        False for an absent resource or a different resource kind.

    Raises
    ------
    SetupError
        When access to the resource cannot be established.
    """
    try:
        return kind(observe(path))
    except FileNotFoundError:
        return False
    except OSError as error:
        message = f"Cannot inspect setup resource {path}: {error}"
        raise SetupError(message) from error


def manager_limits(
    *,
    runner: Runner,
    prlimit: cabc.Callable[[int, int], tuple[int, int]],
    sleep: cabc.Callable[[float], None],
    retry_delays: cabc.Sequence[float] = (0.1, 0.3),
) -> tuple[int, list[Path]]:
    """Read the actual manager's limits, even from a restricted shell.

    The composition root supplies the bus runner, process-limit reader and
    retry delay so transport, kernel inspection and waiting remain explicit.

    Returns
    -------
    tuple[int, list[Path]]
        Hard descriptor ceiling and unit directories in priority order.

    Raises
    ------
    SetupError
        If the user bus or manager process cannot be queried.
    """
    try:
        pid, roots = _discover_manager(runner, sleep, retry_delays)
        hard = prlimit(pid, resource.RLIMIT_NOFILE)[1]
    except (bus_properties.BusQueryError, systemd.SystemdError, OSError) as error:
        message = f"Check user bus access and manager process limits: {error}"
        raise SetupError(message) from error
    return hard, [Path(root) for root in roots]


def _discover_manager(
    runner: Runner,
    sleep: cabc.Callable[[float], None],
    retry_delays: cabc.Sequence[float],
) -> tuple[int, list[str]]:
    """Allow a cold broker to register systemd after a user manager restart.

    Returns
    -------
    tuple[int, list[str]]
        The manager PID and unit paths from a complete discovery attempt.
    """
    for delay in retry_delays:
        try:
            return bus_properties.manager_identity(runner)
        except bus_properties.BusCallError:
            sleep(delay)
    return bus_properties.manager_identity(runner)


def check_units(paths: list[Path], units: Path, assets: Path) -> None:
    """Reject alternate units or overrides, including an old history timer.

    Raises
    ------
    SetupError
        If setup cannot establish a single owner.
    """
    if units not in paths:
        message = f"Reconcile XDG_CONFIG_HOME with user manager UnitPath: {units}"
        raise SetupError(message)
    for asset in assets.iterdir():
        if asset.suffix != ".toml":
            _check_unit(paths, units / asset.name)


def _check_unit(paths: list[Path], destination: Path) -> None:
    """Check all drop-in scopes, including e.g. buildlimits-.service.d."""
    names = [destination.name, destination.suffix[1:]]
    prefix = destination.stem
    while "-" in prefix:
        prefix = prefix.rsplit("-", 1)[0]
        names.append(f"{prefix}-{destination.suffix}")
    for directory in paths:
        fragment = directory / destination.name
        candidates = [directory / f"{name}.d" for name in names]
        if fragment != destination:
            candidates.append(fragment)
        for candidate in candidates:
            _require_absent(candidate)


def _require_absent(path: Path) -> None:
    """Fail closed on unreadable directories and dangling links such as masks.

    Raises
    ------
    SetupError
        For a conflicting file or directory.
    """
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    # Distributions ship empty directories such as systemd/user/slice.d.
    general = path.name in {"slice.d", "service.d", "timer.d"} and stat.S_ISDIR(mode)
    if general and not any(path.iterdir()):
        return
    message = f"Reconcile conflicting user unit or drop-in before setup: {path}"
    raise SetupError(message)


def host_problem(options: argparse.Namespace, probe: HostProbe) -> str | None:
    """Find the first host issue, for example reporting unavailable cgroups.

    Returns
    -------
    str | None
    """
    if not probe.has_controllers:
        return "Enable cgroup v2 before installing Buildlimits"
    if not probe.has_manager_socket:
        return "Start the systemd user manager and check XDG_RUNTIME_DIR"
    return _backend_problem(options, probe)


def _backend_problem(options: argparse.Namespace, probe: HostProbe) -> str | None:
    """Explain why the selected optional backend cannot be used.

    Returns
    -------
    str | None
        An actionable backend failure, or no failure.
    """
    if options.guildmaster and not probe.device_ready(options.guildmaster):
        return f"Check Guildmaster device and access: {options.guildmaster}"
    if options.kache and not probe.is_socket(options.kache):
        return f"Start the external kache daemon at {options.kache}"
    return None
