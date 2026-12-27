"""Activate and identify the user manager during explicit standalone apply.

Cold-registration retries receive a runner, delay and bounded schedule from
setup_cli. Only BusCallError is retried. Valid identity is passed to the
separate kernel query, and actionable failures become SetupError.
"""

import typing as typ

from buildlimits import bus_properties, systemd
from buildlimits.setup_contract import SetupError
from buildlimits.setup_limits import manager_limits

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.systemd import Runner


def activate_and_read_limits(
    *,
    runner: Runner,
    prlimit: cabc.Callable[[int, int], tuple[int, int]],
    sleep: cabc.Callable[[float], None],
    retry_delays: cabc.Sequence[float] = (0.1, 0.3),
) -> tuple[int, list[Path]]:
    """Activate the bus owner, retry cold registration and read its ceiling.

    Returns
    -------
    tuple[int, list[Path]]
        Hard descriptor ceiling and ordered unit directories.

    Raises
    ------
    SetupError
        When registration or kernel inspection cannot establish safe limits.
    """
    try:
        pid, roots = activate_and_identify(runner, sleep, retry_delays)
        return manager_limits(pid, roots, prlimit)
    except (bus_properties.BusQueryError, systemd.SystemdError, OSError) as error:
        message = f"Check user bus access and manager process limits: {error}"
        raise SetupError(message) from error


def activate_and_identify(
    runner: Runner,
    sleep: cabc.Callable[[float], None],
    retry_delays: cabc.Sequence[float],
) -> tuple[int, list[str]]:
    """Activate the manager, repeating only failed transport attempts.

    Returns
    -------
    tuple[int, list[str]]
        Validated identity from one complete activation attempt.

    Raises
    ------
    bus_properties.BusCallError
        When all attempts fail, including their total count.
    """
    for delay in retry_delays:
        try:
            return bus_properties.activate_and_identify_manager(runner)
        except bus_properties.BusCallError:
            sleep(delay)
    try:
        return bus_properties.activate_and_identify_manager(runner)
    except bus_properties.BusCallError as error:
        message = (
            f"Manager activation failed after {len(retry_delays) + 1} attempts: {error}"
        )
        raise bus_properties.BusCallError(message) from error
