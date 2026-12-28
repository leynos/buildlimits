"""Explain unmet standalone setup prerequisites from sampled host evidence.

setup_host.validate_prerequisites passes the selected options and the deferred
HostProbe from setup_manager to host_problem. Manager activation and kernel
limit readings belong to setup_activation and setup_limits respectively.
"""

import typing as typ

if typ.TYPE_CHECKING:
    from buildlimits.setup_manager import HostProbe
    from buildlimits.setup_options import SetupOptions


def host_problem(options: SetupOptions, probe: HostProbe) -> str | None:
    """Find the first host issue, for example reporting unavailable cgroups.

    Returns
    -------
    str | None
    """
    if not probe.has_controllers():
        return "Enable cgroup v2 before installing Buildlimits"
    if not probe.has_manager_socket():
        return "Start the systemd user manager and check XDG_RUNTIME_DIR"
    return _backend_problem(options, probe)


def _backend_problem(options: SetupOptions, probe: HostProbe) -> str | None:
    """Explain why the selected optional backend cannot be used.

    Returns
    -------
    str | None
        An actionable backend failure, or no failure.
    """
    if options.guildmaster and not probe.device_ready(options.guildmaster):
        return f"Check Guildmaster device and access: {options.guildmaster}"
    if options.kache and not probe.is_socket(options.kache):
        return f"Start the external kache daemon at {options.kache}"
    return None
