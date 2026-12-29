"""Publish complete standalone setup files without replacing destinations.

setup_cli supplies destinations and rendered files after host validation.
Every conflict is checked before exclusive no-replacement publication. Setup
never activates units or changes Cargo configuration.
"""

import tempfile
from pathlib import Path

from buildlimits.setup_contract import ARCHIVE_UNIT, CACHE_UNIT, SetupError


def install(units: Path, files: dict[Path, str]) -> None:
    """Publish complete files without replacing any destination, even on races.

    For example a second identical invocation leaves all inodes unchanged.
    """
    _check_optional_units(units, files)
    validate_destinations(files)
    missing = {path: content for path, content in files.items() if not path.exists()}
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


def validate_destinations(files: dict[Path, str]) -> None:
    """Validate every destination before publishing, e.g. reject conflicts.

    Conflicting destinations propagate SetupError from the validation leaf.
    """
    for path, content in files.items():
        _validate_destination(path, content)


def _validate_destination(path: Path, content: str) -> None:
    """Validate one destination, for example accepting an identical file.

    Raises
    ------
    SetupError
    """
    if path.is_symlink() or path.with_name(path.name + ".d").exists():
        message = f"Review symlink or drop-ins for {path}"
        raise SetupError(message)
    if not path.exists():
        return
    if _matches_file(path, content):
        return
    message = f"Conflicting {path}. Quiesce builds and migrate manually"
    raise SetupError(message)


def _matches_file(path: Path, content: str) -> bool:
    """Compare installed content, for example preserving an identical file.

    Returns
    -------
    bool
    """
    return path.is_file() and path.read_bytes() == content.encode()
