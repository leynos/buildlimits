"""Compose standalone setup input, rendering and explicit installation.

The command boundary resolves environment, executable lookup and installed
metadata, then passes them to setup_options, setup_render and setup_install.
Preview prints the plan. Apply checks host ownership and publishes files.
Activation and Cargo handover remain separate operator actions.
"""

import os
import shutil
import sys
import typing as typ
from importlib import metadata
from pathlib import Path

from buildlimits import setup_install, setup_options, setup_render
from buildlimits.setup_manager import SetupError, host_probe
from buildlimits.setup_scripts import installed_scripts

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def main(
    argv: cabc.Sequence[str] | None = None,
    *,
    records: cabc.Callable[[str], list[metadata.PackagePath] | None] = metadata.files,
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
        root = setup_options.config_root({
            "HOME": str(Path.home()),
            "XDG_CONFIG_HOME": os.environ.get("XDG_CONFIG_HOME", ""),
        })
        binary = setup_options.resolve_cache(
            setup_options.cache_mode(options), shutil.which
        )
        files = setup_render.render(
            options,
            root,
            setup_render.asset_fields(
                options,
                binary,
                installed_scripts(records("buildlimits"), history=options.history),
            ),
        )
        if options.apply:
            units = root / "systemd/user"
            setup_install.check_host(options, units, host_probe(os.environ))
            setup_install.install(units, files)
            print("Run systemctl --user daemon-reload and verify units before enabling")
        else:
            for path, content in files.items():
                print(f"# {path}\n{content}")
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
