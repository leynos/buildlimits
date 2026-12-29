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
    missing = validate_destinations(files)
    for path, content in files.items():
        if path in missing:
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


def validate_destinations(files: dict[Path, str]) -> set[Path]:
    """Validate every destination before publishing, e.g. reject conflicts.

    Conflicting destinations propagate SetupError from the validation leaf.

    Returns
    -------
    set[Path]
        Destinations observed missing during validation, before publication.
    """
    missing = set()
    for path, content in files.items():
        if _validate_destination(path, content):
            missing.add(path)
    return missing


def _validate_destination(path: Path, content: str) -> bool:
    """Validate one destination, for example accepting an identical file.

    Returns
    -------
    bool
        Whether the path needs exclusive publication.

    Raises
    ------
    SetupError
    OSError
        If inspecting the destination fails.
    """  # ruff: ignore[extraneous-docstring-exception] - called readers raise these errors.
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

    Raises
    ------
    OSError
        If reading the installed file fails.
    """  # ruff: ignore[extraneous-docstring-exception] - called readers raise these errors.
    return path.is_file() and path.read_bytes() == content.encode()
