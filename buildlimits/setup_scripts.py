"""Resolve standalone unit commands from the installed distribution record.

setup_cli calls installed_scripts when constructing template fields. The
command selector requires status, rustc and rustdoc records plus exactly one
executable for each selected service, including the optional archive command.
Missing metadata, ambiguous entries and unusable files raise SetupError so
setup cannot render a service referring to an unverified installation.
"""

import dataclasses as dc
import os
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from importlib import metadata
from pathlib import Path

from buildlimits.setup_contract import SetupError


@dc.dataclass(frozen=True, slots=True)
class FileQueries:
    """Filesystem queries used only when resolving recorded setup commands.

    For example, an injected resolver can supply a recorded installation root
    while the default queries inspect the installed filesystem.
    """

    resolve: cabc.Callable[[Path], Path] = Path.resolve
    is_file: cabc.Callable[[Path], bool] = Path.is_file


def installed_scripts(
    files: list[metadata.PackagePath] | None,
    *,
    history: bool,
    is_executable: cabc.Callable[[Path], bool] = lambda path: os.access(path, os.X_OK),
    files_on_host: FileQueries = FileQueries(),
) -> dict[str, Path]:
    """Validate the installation and return template commands for selected units.

    Returns
    -------
    dict[str, Path]
        Absolute service paths, e.g. the archive command for history.

    Raises
    ------
    SetupError
        When metadata is missing or required commands are unusable.
    """
    if files is None:
        message = "Reinstall Buildlimits with its distribution metadata"
        raise SetupError(message)
    for name in ("status", "rustc", "rustdoc"):
        _command(files, name, is_executable, files_on_host)
    scripts = {
        "supervisor": _command(files, "supervisor", is_executable, files_on_host)
    }
    if history:
        scripts["archive"] = _command(
            files, "outcome-archive", is_executable, files_on_host
        )
    return scripts


def _command(
    files: list[metadata.PackagePath],
    name: str,
    is_executable: cabc.Callable[[Path], bool],
    files_on_host: FileQueries,
) -> Path:
    """Select one recorded console script, e.g. build-limits-rustc.

    This leaf filesystem adapter validates the actual installed path at use
    time. Resolution, file inspection and executable checks are independent
    readers, with filesystem operations selected by the command boundary.

    Returns
    -------
    Path
        An executable installed path.

    Raises
    ------
    SetupError
        If the selected command is missing, ambiguous or unusable.
    OSError
        If filesystem or kernel inspection fails.
    """  # ruff: ignore[extraneous-docstring-exception] - called readers raise these errors.
    matches = [entry for entry in files if entry.name == f"build-limits-{name}"]
    if len(matches) != 1:
        reason = "ambiguous records" if matches else "missing record"
        message = f"Reinstall Buildlimits: {reason} for build-limits-{name}"
        raise SetupError(message)
    executable = files_on_host.resolve(Path(matches[0].locate()))
    if not files_on_host.is_file(executable):
        message = f"Reinstall Buildlimits, missing executable {executable}"
        raise SetupError(message)
    if not is_executable(executable):
        message = f"Reinstall Buildlimits, non-executable command {executable}"
        raise SetupError(message)
    return executable
