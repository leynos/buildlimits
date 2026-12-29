"""Explain unmet standalone setup prerequisites from sampled host evidence.

setup_host.validate_prerequisites passes the selected options and the deferred
HostProbe from setup_manager to host_problem. Manager activation and kernel
limit readings belong to setup_activation and setup_limits respectively.
"""

import dataclasses as dc
import enum
import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path

    from buildlimits.setup_manager import HostProbe
    from buildlimits.setup_options import SetupOptions


class Reason(enum.Enum):
    """The missing sampled prerequisite for the selected setup mode."""

    CONTROLLERS = "controllers"
    MANAGER = "manager"
    DEVICE = "device"
    DAEMON = "daemon"


@dc.dataclass(frozen=True, slots=True)
class Problem:
    """A prerequisite failure with the affected resource where applicable."""

    reason: Reason
    path: Path | None = None


def host_problem(options: SetupOptions, probe: HostProbe) -> Problem | None:
    """Find the first host issue, for example reporting unavailable cgroups.

    Returns
    -------
    Problem | None
    """
    if not probe.has_controllers():
        return Problem(Reason.CONTROLLERS)
    if not probe.has_manager_socket():
        return Problem(Reason.MANAGER)
    return _backend_problem(options, probe)


def _backend_problem(options: SetupOptions, probe: HostProbe) -> Problem | None:
    """Explain why the selected optional backend cannot be used.

    Returns
    -------
    Problem | None
        An actionable backend failure, or no failure.
    """
    if options.guildmaster and not probe.device_ready(options.guildmaster):
        return Problem(Reason.DEVICE, options.guildmaster)
    if options.kache and not probe.is_socket(options.kache):
        return Problem(Reason.DAEMON, options.kache)
    return None
