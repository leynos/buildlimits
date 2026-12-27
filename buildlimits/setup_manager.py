"""Read-only preflight of the effective user manager for standalone setup."""

import dataclasses as dc
import os
import resource
import stat
import time
import typing as typ
from pathlib import Path

from buildlimits import bus_properties, systemd
from buildlimits.config import runtime_dir

if typ.TYPE_CHECKING:
    import collections.abc as cabc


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


def host_probe(env: cabc.Mapping[str, str]) -> HostProbe:
    """Select the local probes, e.g. the caller's user manager socket.

    Returns
    -------
    HostProbe
        Prerequisites for this invocation.
    """
    private = runtime_dir(env).parent / "systemd/private"
    return HostProbe(
        has_controllers=Path("/sys/fs/cgroup/cgroup.controllers").is_file(),
        has_manager_socket=private.is_socket(),
        limits=manager_limits,
        device_ready=_device_ready,
        is_socket=Path.is_socket,
    )


def _device_ready(path: Path) -> bool:
    """Check access to a character device, e.g. the Guildmaster pool.

    Returns
    -------
    bool
    """
    return path.is_char_device() and os.access(path, os.R_OK | os.W_OK)


def manager_limits() -> tuple[int, list[Path]]:
    """Read the actual manager's limits, even from a restricted shell.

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
        pid, roots = _discover_manager()
        hard = resource.prlimit(pid, resource.RLIMIT_NOFILE)[1]
    except (bus_properties.BusQueryError, systemd.SystemdError, OSError) as error:
        message = f"Check user bus access and manager process limits: {error}"
        raise SetupError(message) from error
    return hard, [Path(root) for root in roots]


def _discover_manager() -> tuple[int, list[str]]:
    """Allow a cold broker to register systemd after a user manager restart.

    Returns
    -------
    tuple[int, list[str]]
        The manager PID and unit paths from a complete discovery attempt.
    """
    for delay in (0.1, 0.3):
        try:
            return bus_properties.manager_identity(systemd.run)
        except bus_properties.BusCallError:
            time.sleep(delay)
    return bus_properties.manager_identity(systemd.run)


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
