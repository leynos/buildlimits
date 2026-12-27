"""Resolve standalone unit commands from the installed distribution record."""

import os
from importlib import metadata
from pathlib import Path

from buildlimits.setup_manager import SetupError


def installed_scripts(*, history: bool) -> dict[str, Path]:
    """Validate the installation and return template commands for selected units.

    Returns
    -------
    dict[str, Path]
        Absolute service paths, e.g. the archive command for history.
    """
    files = _record()
    for name in ("status", "rustc", "rustdoc"):
        _command(files, name)
    scripts = {"supervisor": _command(files, "supervisor")}
    if history:
        scripts["archive"] = _command(files, "outcome-archive")
    return scripts


def _record() -> list[metadata.PackagePath]:
    """Read the installer record, including scripts outside site-packages.

    Returns
    -------
    list[metadata.PackagePath]
        Recorded files relative to the installed package root.

    Raises
    ------
    SetupError
        If Buildlimits has no distribution metadata.
    """
    try:
        return metadata.files("buildlimits") or []
    except metadata.PackageNotFoundError as error:
        message = "Reinstall Buildlimits with its distribution metadata"
        raise SetupError(message) from error


def _command(files: list[metadata.PackagePath], name: str) -> Path:
    """Select one recorded console script, e.g. build-limits-rustc.

    Returns
    -------
    Path
        An executable installed path.

    Raises
    ------
    SetupError
        If the selected command is missing, ambiguous or unusable.
    """
    matches = [entry for entry in files if entry.name == f"build-limits-{name}"]
    if len(matches) != 1:
        message = f"Reinstall Buildlimits to locate build-limits-{name}"
        raise SetupError(message)
    executable = Path(matches[0].locate()).resolve()
    if not executable.is_file() or not os.access(executable, os.X_OK):
        message = f"Reinstall Buildlimits, missing executable {executable}"
        raise SetupError(message)
    return executable
