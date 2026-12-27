"""Validate host ownership and publish complete standalone setup files.

setup_cli supplies resolved options, HostProbe observations and rendered files.
Every conflict is checked before exclusive no-replacement publication. Setup
never activates units or changes Cargo configuration.
"""

import resource
import tempfile
import typing as typ
from pathlib import Path

from buildlimits.setup_conflicts import check_units
from buildlimits.setup_contract import ARCHIVE_UNIT, CACHE_UNIT, MIN_NOFILE, SetupError
from buildlimits.setup_prerequisites import host_problem

if typ.TYPE_CHECKING:
    import argparse

    from buildlimits.setup_manager import HostProbe


def check_host(
    options: argparse.Namespace, units: Path, probe: HostProbe, assets: Path
) -> None:
    """Check prerequisites before writing, including e.g. Guildmaster access.

    Raises
    ------
    SetupError
        If a required host resource is unavailable.
    """
    problem = host_problem(options, probe)
    if problem:
        raise SetupError(problem)
    hard, paths = probe.activate_and_read_limits()
    if hard != resource.RLIM_INFINITY and hard < MIN_NOFILE:
        message = f"Raise the user manager hard LimitNOFILE to {MIN_NOFILE}"
        raise SetupError(message)
    check_units(paths, units, assets)


def install(units: Path, files: dict[Path, str]) -> None:
    """Publish complete files without replacing any destination, even on races.

    For example a second identical invocation leaves all inodes unchanged.
    """
    _check_optional_units(units, files)
    missing = {
        path: content
        for path, content in files.items()
        if _requires_publication(path, content)
    }
    for path, content in missing.items():
        _publish_file(path, content)


def _publish_file(path: Path, content: str) -> None:
    """Publish one staged file, for example linking it atomically at destination."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / path.name
        staged.write_bytes(content.encode())
        staged.chmod(0o600)
        path.hardlink_to(staged)


def _check_optional_units(units: Path, files: dict[Path, str]) -> None:
    """Reject unmanaged optional units before writes, for example an old timer.

    Raises
    ------
    SetupError
    """
    for name in (CACHE_UNIT, f"{ARCHIVE_UNIT}.service", f"{ARCHIVE_UNIT}.timer"):
        existing = units / name
        if existing not in files and existing.exists(follow_symlinks=False):
            message = f"Review existing optional unit before migration: {existing}"
            raise SetupError(message)


def _requires_publication(path: Path, content: str) -> bool:
    """Validate one destination, for example accepting an identical file.

    Returns
    -------
    bool

    Raises
    ------
    SetupError
    """
    if path.is_symlink() or path.with_name(path.name + ".d").exists():
        message = f"Review symlink or drop-ins for {path}"
        raise SetupError(message)
    if not path.exists():
        return True
    if _matches_file(path, content):
        return False
    message = f"Conflicting {path}. Quiesce builds and migrate manually"
    raise SetupError(message)


def _matches_file(path: Path, content: str) -> bool:
    """Compare installed content, for example preserving an identical file.

    Returns
    -------
    bool
    """
    return path.is_file() and path.read_bytes() == content.encode()
