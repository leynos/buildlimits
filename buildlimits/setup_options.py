"""Parse and validate standalone setup choices before inspecting the host.

setup_cli composes environment and executable lookup, then passes them to
these option helpers. Invalid command arguments exit through argparse. Semantic
failures raise SetupError before rendering or writes.
"""

import argparse
import dataclasses as dc
import typing as typ
from pathlib import Path

from buildlimits.setup_contract import SetupError

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class SetupOptions:
    """Standalone choices, e.g. SetupOptions(slots=4) previews four slots."""

    slots: int = 2
    render: bool = False
    apply: bool = False
    guildmaster: Path | None = None
    sccache: bool = False
    kache: Path | None = None
    history: bool = False


def arguments(argv: cabc.Sequence[str] | None) -> SetupOptions:
    """Parse setup options, for example --slots 4 selects four local slots.

    Returns
    -------
    SetupOptions
        Validated option combinations.
    """
    parser = argparse.ArgumentParser(prog="build-limits-setup")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--render", action="store_true", help="preview only (default)")
    mode.add_argument("--apply", action="store_true", help="install missing files")
    parser.add_argument("--slots", type=int, default=2)
    parser.add_argument("--guildmaster", type=Path, metavar="DEVICE")
    cache = parser.add_mutually_exclusive_group()
    cache.add_argument("--sccache", action="store_true")
    cache.add_argument("--kache", type=Path, metavar="SOCKET")
    parser.add_argument("--history", action="store_true", help="record and archive")
    options = parser.parse_args(argv)
    if options.slots < 1:
        parser.error("--slots must be positive")
    if options.history and not options.sccache:
        parser.error("--history requires --sccache")
    for path in (options.guildmaster, options.kache):
        if path and not path.is_absolute():
            parser.error("device and socket paths must be absolute")
    return SetupOptions(**vars(options))


def resolve_cache(mode: str, which: cabc.Callable[[str], str | None]) -> Path | None:
    """Find an optional cache, e.g. sccache on the caller's PATH.

    Returns
    -------
    Path | None
        Absolute executable path or None for direct builds.

    Raises
    ------
    SetupError
        If the selected command is unavailable.
    """
    if mode == "direct":
        return None
    executable = which(mode)
    if not executable:
        message = f"Install {mode} on PATH before selecting it"
        raise SetupError(message)
    return Path(executable).absolute()


def cache_mode(options: SetupOptions) -> str:
    """Select cache mode, e.g. a configured socket selects kache.

    Returns
    -------
    str
    """
    if options.kache:
        return "kache"
    if options.sccache:
        return "sccache"
    return "direct"


def config_root(env: cabc.Mapping[str, str]) -> Path:
    """Locate the configuration root, e.g. the user's .config directory.

    Returns
    -------
    Path

    Raises
    ------
    SetupError
        When XDG_CONFIG_HOME is relative.
    """
    root = Path(env.get("XDG_CONFIG_HOME") or Path(env["HOME"]) / ".config")
    if not root.is_absolute():
        message = "Set XDG_CONFIG_HOME to an absolute path"
        raise SetupError(message)
    return root
