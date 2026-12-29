"""Activate and identify the user manager during explicit standalone apply.

Cold-registration retries receive a runner, delay and bounded schedule from
setup_cli. Only BusCallError is retried. Valid identity is passed to the
separate kernel query at the CLI composition boundary.
"""

import typing as typ

from buildlimits import bus_properties

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.systemd import Runner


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
    """  # ruff: ignore[extraneous-docstring-exception] - called readers raise these errors.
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
    return bus_properties.manager_identity(owner, paths)
