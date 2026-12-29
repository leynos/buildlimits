"""Activate and identify the user manager during explicit standalone apply.

Cold-registration retries receive a runner, delay and bounded schedule from
setup_cli. Only BusCallError is retried. Valid identity is passed to the
separate kernel query, and actionable failures become SetupError.
"""

import typing as typ

from buildlimits import bus_properties, systemd
from buildlimits.json_values import nonnegative_integer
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

    Exhausted transport attempts propagate BusCallError with their count.
    """
    return retry_activation(
        lambda: activate_and_identify_manager(runner), retry_delays, sleep
    )


def retry_activation(
    attempt: cabc.Callable[[], tuple[int, list[str]]],
    retry_delays: cabc.Sequence[float],
    sleep: cabc.Callable[[float], None],
) -> tuple[int, list[str]]:
    """Retry transport failures with the supplied delays, e.g. two waits.

    Returns
    -------
    tuple[int, list[str]]
        The first successful identity.

    Raises
    ------
    bus_properties.BusCallError
        When all attempts fail.
    """
    for delay in retry_delays:
        try:
            return attempt()
        except bus_properties.BusCallError:
            sleep(delay)
    try:
        return attempt()
    except bus_properties.BusCallError as error:
        message = (
            f"Manager activation failed after {len(retry_delays) + 1} attempts: {error}"
        )
        raise bus_properties.BusCallError(message) from error


def activate_and_identify_manager(runner: Runner) -> tuple[int, list[str]]:
    """Activate and identify the manager for explicit standalone setup.

    Querying UnitPath can activate the user manager through the bus broker.
    Standalone setup calls this probe only during explicit apply preflight.

    Returns
    -------
    tuple[int, list[str]]
        The bus owner's process ID and ordered directories, e.g. user units.

    Raises
    ------
    BusQueryError
        If either property is unavailable or malformed.
    """
    # Address the manager first. A broker PID lookup alone cannot activate
    # a manager whose well-known name has not yet been registered.
    paths = bus_properties.read_value(
        runner,
        "get-property",
        bus_properties.SERVICE,
        bus_properties.ROOT,
        f"{bus_properties.SERVICE}.Manager",
        "UnitPath",
    )
    bus = "org.freedesktop.DBus"
    owner = bus_properties.read_value(
        runner,
        "call",
        bus,
        "/org/freedesktop/DBus",
        bus,
        "GetConnectionUnixProcessID",
        "s",
        bus_properties.SERVICE,
    )
    match owner, paths:
        case {"type": "u", "data": [value]}, {"type": "as", "data": list() as roots}:
            pid = nonnegative_integer(value)
            absolute_paths = all(
                isinstance(path, str) and path.startswith("/") for path in roots
            )
            if pid and absolute_paths:
                return pid, roots
    message = "Check user manager PID and UnitPath on the user bus"
    raise bus_properties.BusQueryError(message)
