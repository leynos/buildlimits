"""The package-cache scenario under a toolchain chosen by the environment.

A rustup proxy with no default toolchain runs only when ``RUSTUP_TOOLCHAIN``
names one. A fake proxy with the same rule stands in for it, so these tests
need no rustup, no toolchain and no network.
"""

import contextlib
import os
import types
import typing as typ
from pathlib import Path

import pytest
from package_cache_knock_on import build_rig
from package_cache_registry import LoopbackRegistry
from package_cache_scenario import CargoInvocation, create_world, start_cargo
from package_cache_timing import HOST_TIMING

if typ.TYPE_CHECKING:
    from package_cache_knock_on import Rig

SELECTED_TOOLCHAIN = "selected-by-environment"
FINISH_SECONDS = 20
_PROXY = """#!/bin/sh
if [ -z "$RUSTUP_TOOLCHAIN" ]; then
    echo 'error: no override and no default toolchain set' >&2
    exit 1
fi
echo "$1 $RUSTUP_TOOLCHAIN" >> "$0.log"
"""


@pytest.fixture
def proxy(tmp_path: Path) -> Path:
    """Install a ``cargo`` that refuses to run without a selected toolchain.

    Returns
    -------
    Path
        The executable; it logs each subcommand and toolchain beside itself.
    """
    cargo = tmp_path / "bin" / "cargo"
    cargo.parent.mkdir()
    cargo.write_text(_PROXY)
    cargo.chmod(0o755)
    return cargo


def _rig(
    owned: contextlib.ExitStack, root: Path, cargo: Path, host: dict[str, str]
) -> Rig:
    """Prepare a world and wire its rig, both starting from ``host``.

    Returns
    -------
    Rig
        The rig the measured commands would run under, with no supervisor.
    """
    work = root / "work"
    work.mkdir()
    harness = typ.cast("typ.Any", types.SimpleNamespace(env=host, work=work))
    registry = LoopbackRegistry(root / "registry")
    world = create_world(root / "world", registry, cargo, host)
    return build_rig(owned, harness, world, Path("/bin/true"), HOST_TIMING)


def test_a_toolchain_selected_only_by_the_environment_runs_every_command(
    tmp_path: Path, proxy: Path
) -> None:
    """Preparation and a measured command both run the selected toolchain."""
    host = {
        "PATH": f"{proxy.parent}{os.pathsep}{os.defpath}",
        "RUSTUP_TOOLCHAIN": SELECTED_TOOLCHAIN,
    }
    with contextlib.ExitStack() as owned:
        rig = _rig(owned, tmp_path, proxy, host)
        fetch = CargoInvocation("cargo", ("fetch",), rig.world.locked)
        result = start_cargo(owned, rig.world, rig.environment, fetch).finish(
            FINISH_SECONDS
        )

    assert result.status == 0, result.stderr
    assert Path(f"{proxy}.log").read_text(encoding="utf-8").splitlines() == [
        f"generate-lockfile {SELECTED_TOOLCHAIN}",
        f"fetch {SELECTED_TOOLCHAIN}",
    ], "both steps ran the toolchain the host selected"


def test_no_toolchain_is_selected_when_the_host_names_none(tmp_path: Path) -> None:
    """Without the variable, both steps leave the choice to the proxy's default."""
    with contextlib.ExitStack() as owned:
        rig = _rig(owned, tmp_path, Path("/bin/true"), {"PATH": os.defpath})

    assert "RUSTUP_TOOLCHAIN" not in rig.world.environment, "preparation"
    assert "RUSTUP_TOOLCHAIN" not in rig.environment, "measured commands"
