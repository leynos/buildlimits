"""Validate sampled host prerequisites and unit ownership before publication.

setup_cli runs prerequisite queries, invokes its separate activation command,
then validates the resulting manager limits and unit search paths here. These
functions perform no activation, retries or writes.
"""

import typing as typ

from buildlimits.setup_conflicts import check_units
from buildlimits.setup_contract import MIN_NOFILE, SetupError
from buildlimits.setup_limits import supports_descriptors

if typ.TYPE_CHECKING:
    from pathlib import Path


def inspect_manager(
    units: Path, identity: tuple[int, list[Path]], assets: Path
) -> None:
    """Validate an already observed ceiling and unit search path.

    Raises
    ------
    SetupError
        If the ceiling or existing unit ownership prevents installation.
    """  # ruff: ignore[extraneous-docstring-exception] - called readers raise these errors.
    hard, paths = identity
    validate_ceiling(hard)
    check_units(paths, units, assets)


def validate_ceiling(hard: int) -> None:
    """Check the sampled descriptor ceiling without inspecting the host.

    Raises
    ------
    SetupError
        If the sampled ceiling cannot grant the required limit.
    """
    if not supports_descriptors(hard, MIN_NOFILE):
        message = f"Raise the user manager hard LimitNOFILE to {MIN_NOFILE}"
        raise SetupError(message)
