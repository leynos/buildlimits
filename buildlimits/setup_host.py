"""Validate sampled host prerequisites and unit ownership before publication.

setup_cli runs prerequisite queries, invokes its separate activation command,
then validates the resulting manager limits and unit search paths here. These
functions perform no activation, retries or writes.
"""

import typing as typ

from buildlimits.setup_conflicts import check_units
from buildlimits.setup_contract import MIN_NOFILE, SetupError
from buildlimits.setup_limits import supports_descriptors
from buildlimits.setup_prerequisites import host_problem

if typ.TYPE_CHECKING:
    from pathlib import Path

    from buildlimits.setup_manager import HostProbe
    from buildlimits.setup_options import SetupOptions


def validate_prerequisites(options: SetupOptions, probe: HostProbe) -> None:
    """Reject absent resource observations without activating a manager.

    Raises
    ------
    SetupError
        When a selected host resource is unavailable.
    """
    problem = host_problem(options, probe)
    if problem:
        raise SetupError(problem)


def validate_manager(
    units: Path, identity: tuple[int, list[Path]], assets: Path
) -> None:
    """Validate an already observed ceiling and unit search path.

    Raises
    ------
    SetupError
        If the ceiling or existing unit ownership prevents installation.
    """
    hard, paths = identity
    if not supports_descriptors(hard, MIN_NOFILE):
        message = f"Raise the user manager hard LimitNOFILE to {MIN_NOFILE}"
        raise SetupError(message)
    check_units(paths, units, assets)
