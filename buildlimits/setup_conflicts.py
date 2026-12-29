"""Check existing user-unit ownership before standalone publication.

setup_host supplies manager search paths and selected package assets.
These checks only inspect fragments and drop-ins. Missing paths are allowed,
while competing or unreadable resources block installation before writes.
"""

import stat
import typing as typ

from buildlimits.setup_contract import SetupError

if typ.TYPE_CHECKING:
    from pathlib import Path


def check_units(paths: list[Path], units: Path, assets: Path) -> None:
    """Reject alternate units or overrides, including an old history timer.

    Raises
    ------
    SetupError
        If setup cannot establish a single owner.
    OSError
        If filesystem or kernel inspection fails.
    """  # ruff: ignore[extraneous-docstring-exception] - called readers raise these errors.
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
    OSError
        If filesystem or kernel inspection fails.
    """  # ruff: ignore[extraneous-docstring-exception] - called readers raise these errors.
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
