"""Compose a standalone setup plan and present or apply it explicitly.

system_inputs and host_probe select the production readers. compose_plan
accepts injected Inputs and produces a Plan without publication. main prints
the plan or checks host ownership before exclusive installation. Enabling services
and Cargo handover remain separate operator actions.
"""

import dataclasses as dc
import os
import resource
import shutil
import sys
import time
import typing as typ
from importlib import metadata
from pathlib import Path

from buildlimits import (
    bus_properties,
    setup_activation,
    setup_host,
    setup_install,
    setup_limits,
    setup_manager,
    setup_options,
    setup_prerequisites,
    setup_render,
    systemd,
)
from buildlimits.setup_contract import ASSETS, SetupError
from buildlimits.setup_scripts import installed_scripts

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.setup_manager import HostProbe


def activate_manager(
    *,
    runner: systemd.Runner = systemd.run,
    prlimit: cabc.Callable[[int, int], tuple[int, int]] = resource.prlimit,
    sleep: cabc.Callable[[float], None] = time.sleep,
) -> tuple[int, list[Path]]:
    """Activate the manager and read limits using production command readers.

    Returns
    -------
    tuple[int, list[Path]]
        Hard ceiling and unit search paths after bounded cold registration.

    Raises
    ------
    SetupError
        If manager activation or kernel inspection fails.
    """
    try:
        pid, roots = setup_activation.activate_and_identify(runner, sleep, (0.1, 0.3))
        return setup_limits.manager_limits(pid, roots, prlimit)
    except (bus_properties.BusQueryError, systemd.SystemdError, OSError) as error:
        message = f"Check user bus access and manager process limits: {error}"
        raise SetupError(message) from error


@dc.dataclass(frozen=True, slots=True)
class Context:
    """Environment, home and executable lookup for one command invocation."""

    env: cabc.Mapping[str, str]
    home: Path
    which: cabc.Callable[[str], str | None]


@dc.dataclass(frozen=True, slots=True)
class Package:
    """Installed distribution evidence and the assets used for rendering."""

    records: cabc.Callable[[str], list[metadata.PackagePath] | None]
    assets: Path = ASSETS
    is_executable: cabc.Callable[[Path], bool] = lambda path: os.access(path, os.X_OK)


@dc.dataclass(frozen=True, slots=True)
class Inputs:
    """Purpose-shaped command context, package evidence and host operations."""

    context: Context
    package: Package
    probe: cabc.Callable[[cabc.Mapping[str, str]], HostProbe]
    activate: cabc.Callable[[], tuple[int, list[Path]]] = activate_manager


@dc.dataclass(frozen=True, slots=True)
class Plan:
    """Resolved destinations and deferred resource readers for one invocation."""

    files: dict[Path, str]
    units: Path
    apply: bool
    assets: Path


def compose_plan(options: setup_options.SetupOptions, inputs: Inputs) -> Plan:
    """Resolve one invocation without publishing files.

    Returns
    -------
    Plan
        Files and an explicit choice between preview and publication.
    """
    root = setup_options.config_root({
        **inputs.context.env,
        "HOME": str(inputs.context.home),
    })
    binary = setup_options.resolve_cache(
        setup_options.cache_mode(options), inputs.context.which
    )
    files = setup_render.render(
        options,
        root,
        setup_render.asset_fields(
            options,
            binary,
            installed_scripts(
                inputs.package.records("buildlimits"),
                history=options.history,
                is_executable=inputs.package.is_executable,
            ),
        ),
        inputs.package.assets,
    )
    return Plan(
        files,
        root / "systemd/user",
        options.apply,
        inputs.package.assets,
    )


def host_probe(
    env: cabc.Mapping[str, str], **overrides: typ.Unpack[setup_manager.ProbeInputs]
) -> HostProbe:
    """Compose production host readers with explicit test overrides.

    Returns
    -------
    HostProbe
        Deferred read-only resource observations.
    """
    readers: setup_manager.ProbeInputs = {
        "controllers": Path("/sys/fs/cgroup/cgroup.controllers"),
        "observe": lambda path: path.stat().st_mode,
        "access": os.access,
    }
    readers.update(overrides)
    return setup_manager.host_probe(env, **readers)


def system_inputs(
    *, records: cabc.Callable[[str], list[metadata.PackagePath] | None] = metadata.files
) -> Inputs:
    """Select production readers at the command boundary.

    Returns
    -------
    Inputs
        Environment, home and readers for this invocation.
    """
    return Inputs(
        Context(os.environ, Path.home(), shutil.which),
        Package(records, is_executable=lambda path: os.access(path, os.X_OK)),
        host_probe,
    )


def main(
    argv: cabc.Sequence[str] | None = None,
    *,
    inputs: Inputs | None = None,
    output: typ.TextIO | None = None,
) -> int:
    """Preview files or explicitly activate the manager and provision units.

    For example, build-limits-setup --render prints the local configuration.

    Returns
    -------
    int
        Zero on success, two on a provisioning error.
    """
    options = setup_options.arguments(argv)
    try:
        selected = system_inputs() if inputs is None else inputs
        plan = compose_plan(options, selected)
        if plan.apply:
            validate_prerequisites(options, selected.probe(selected.context.env))
            identity = selected.activate()
            setup_host.inspect_manager(plan.units, identity, plan.assets)
            setup_install.install(plan.units, plan.files)
            print(
                "Run systemctl --user daemon-reload and verify units before enabling",
                file=output,
            )
        else:
            for path, content in plan.files.items():
                print(f"# {path}\n{content}", file=output)
    except metadata.PackageNotFoundError:
        print(
            "build-limits-setup: Reinstall Buildlimits with its distribution metadata",
            file=sys.stderr,
        )
        return 2
    except (OSError, SetupError) as error:
        print(f"build-limits-setup: {error}", file=sys.stderr)
        return 2
    return 0


def validate_prerequisites(
    options: setup_options.SetupOptions, probe: HostProbe
) -> None:
    """Format the first typed prerequisite refusal at the command boundary.

    Raises
    ------
    SetupError
        If a required host resource was observed unavailable.
    """
    problem = setup_prerequisites.host_problem(options, probe)
    if problem is None:
        return
    match problem.reason:
        case setup_prerequisites.Reason.CONTROLLERS:
            message = "Enable cgroup v2 before installing Buildlimits"
        case setup_prerequisites.Reason.MANAGER:
            message = "Start the systemd user manager and check XDG_RUNTIME_DIR"
        case setup_prerequisites.Reason.DEVICE:
            message = f"Check Guildmaster device and access: {problem.path}"
        case setup_prerequisites.Reason.DAEMON:
            message = f"Start the external kache daemon at {problem.path}"
    raise SetupError(message)
