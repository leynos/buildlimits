"""Explain unmet standalone setup prerequisites from sampled host evidence.

setup_manager owns bus and kernel observations. setup_install passes a
HostProbe and the selected options here to obtain an actionable refusal.
These decisions do not query or change the manager.
"""

import typing as typ

if typ.TYPE_CHECKING:
    import argparse

    from buildlimits.setup_manager import HostProbe


def host_problem(options: argparse.Namespace, probe: HostProbe) -> str | None:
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


def _backend_problem(options: argparse.Namespace, probe: HostProbe) -> str | None:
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
