"""Compose a standalone setup plan and present or apply it explicitly.

system_inputs and host_probe select the production readers. compose_plan
accepts injected Inputs and produces a Plan without publication. main prints
the plan or checks host ownership before exclusive installation. Activation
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
    setup_install,
    setup_manager,
    setup_options,
    setup_render,
    systemd,
)
from buildlimits.setup_contract import ASSETS, SetupError
from buildlimits.setup_scripts import installed_scripts

if typ.TYPE_CHECKING:
    import argparse
    import collections.abc as cabc

    from buildlimits.setup_manager import HostProbe


@dc.dataclass(frozen=True, slots=True)
class Inputs:
    """Environment and readers selected by the command boundary."""

    env: cabc.Mapping[str, str]
    home: Path
    which: cabc.Callable[[str], str | None]
    records: cabc.Callable[[str], list[metadata.PackagePath] | None]
    probe: cabc.Callable[[cabc.Mapping[str, str]], HostProbe]
    assets: Path = ASSETS


@dc.dataclass(frozen=True, slots=True)
class Plan:
    """Resolved destinations and sampled prerequisites for one invocation."""

    files: dict[Path, str]
    units: Path
    probe: HostProbe | None
    assets: Path


def compose_plan(options: argparse.Namespace, inputs: Inputs) -> Plan:
    """Resolve one invocation without publishing files.

    Returns
    -------
    Plan
        Files and optional apply-only host observations.
    """
    root = setup_options.config_root({**inputs.env, "HOME": str(inputs.home)})
    binary = setup_options.resolve_cache(
        setup_options.cache_mode(options), inputs.which
    )
    files = setup_render.render(
        options,
        root,
        setup_render.asset_fields(
            options,
            binary,
            installed_scripts(inputs.records("buildlimits"), history=options.history),
        ),
        inputs.assets,
    )
    return Plan(
        files,
        root / "systemd/user",
        inputs.probe(inputs.env) if options.apply else None,
        inputs.assets,
    )


def host_probe(
    env: cabc.Mapping[str, str], **overrides: typ.Unpack[setup_manager.ProbeInputs]
) -> HostProbe:
    """Compose production host readers with explicit test overrides.

    Returns
    -------
    HostProbe
        Observations and an explicit apply-only manager activation command.
    """
    readers: setup_manager.ProbeInputs = {
        "controllers": Path("/sys/fs/cgroup/cgroup.controllers"),
        "observe": lambda path: path.stat().st_mode,
        "access": os.access,
        "runner": systemd.run,
        "prlimit": resource.prlimit,
        "sleep": time.sleep,
        "retry_delays": (0.1, 0.3),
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
    return Inputs(os.environ, Path.home(), shutil.which, records, host_probe)


def main(
    argv: cabc.Sequence[str] | None = None,
    *,
    inputs: Inputs | None = None,
    output: typ.TextIO | None = None,
) -> int:
    """Preview or explicitly install files without changing manager state.

    For example, build-limits-setup --render prints the local configuration.

    Returns
    -------
    int
        Zero on success, two on a provisioning error.
    """
    options = setup_options.arguments(argv)
    try:
        plan = compose_plan(options, system_inputs() if inputs is None else inputs)
        if plan.probe is not None:
            setup_install.check_host(options, plan.units, plan.probe, plan.assets)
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
