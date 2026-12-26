"""Render standalone user units and install missing files on explicit request."""

import argparse
import json
import os
import resource
import shutil
import sys
import tempfile
import typing as typ
from pathlib import Path
from string import Template

from buildlimits.config import runtime_dir

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_ASSETS = Path(__file__).with_name("units")
_CACHE = "buildlimits-sccache.service"
_ARCHIVE = "buildlimits-outcome-archive"
_NOFILE = 65536


class SetupError(Exception):
    """The host cannot safely use this configuration."""


def _arguments(argv: cabc.Sequence[str] | None) -> argparse.Namespace:
    """Parse setup options, for example --slots 4 selects four local slots.

    Returns
    -------
    argparse.Namespace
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
    return options


def _argument(path: Path) -> str:
    """Quote one ExecStart argument, doubling e.g. a literal percent sign.

    Returns
    -------
    str
        A single systemd word.

    Raises
    ------
    SetupError
        For unsupported path characters.
    """
    if not str(path).isprintable() or "$" in str(path):
        message = f"Unsupported systemd path (control character or dollar): {path!r}"
        raise SetupError(message)
    return json.dumps(str(path), ensure_ascii=False).replace("%", "%%")


def _settings(options: argparse.Namespace) -> dict[str, str]:
    """Resolve selected optional tools, leaving direct builds independent of them.

    Returns
    -------
    dict[str, str]
        Template fields, e.g. cache=direct without cache flags.

    Raises
    ------
    SetupError
        When a selected executable is missing.
    """
    lines = []
    if options.guildmaster:
        lines.append(
            f"device = {json.dumps(str(options.guildmaster), ensure_ascii=False)}"
        )
    mode = "kache" if options.kache else "sccache" if options.sccache else "direct"
    server = ""
    if mode != "direct":
        executable = shutil.which(mode)
        if not executable:
            message = f"Install {mode} on PATH before selecting it"
            raise SetupError(message)
        binary = Path(executable).absolute()
        server = _argument(binary)
        lines.append(
            f"{mode}_executable = {json.dumps(str(binary), ensure_ascii=False)}"
        )
    if options.kache:
        lines.append(
            f"kache_socket = {json.dumps(str(options.kache), ensure_ascii=False)}"
        )
    if options.history:
        lines.extend([
            'cache_outcomes = "record"',
            "cache_outcomes_max_age_days = 30",
            "cache_outcomes_max_bytes = 1073741824",
        ])
    return {
        "pool": "guildmaster" if options.guildmaster else "local",
        "slots": str(options.slots),
        "cache": mode,
        "cache_unit": _CACHE if options.sccache else "",
        "server": server,
        "options": "\n".join(lines),
    }


def _render(options: argparse.Namespace) -> dict[Path, str]:
    """Render the selected configuration and units from the installed wheel.

    Returns
    -------
    dict[Path, str]
        Destination and text for each file, e.g. the parent slice.

    Raises
    ------
    SetupError
        When XDG_CONFIG_HOME is relative.
    """
    root = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
    if not root.is_absolute():
        message = "Set XDG_CONFIG_HOME to an absolute path"
        raise SetupError(message)
    config = root / "buildlimits/supervisor.toml"
    scripts = Path(sys.executable).parent
    fields = _settings(options)
    fields.update(
        config=_argument(config),
        supervisor=_argument(scripts / "build-limits-supervisor"),
        archive=_argument(scripts / "build-limits-outcome-archive"),
    )
    files = {}
    for asset in sorted(_ASSETS.iterdir()):
        if asset.name == _CACHE and not options.sccache:
            continue
        if asset.stem == _ARCHIVE and not options.history:
            continue
        path = config if asset.suffix == ".toml" else root / "systemd/user" / asset.name
        files[path] = Template(asset.read_text(encoding="utf-8")).substitute(fields)
    return files


def _check_scripts(options: argparse.Namespace) -> None:
    """Check installed entry points, including the archive tool for history.

    Raises
    ------
    SetupError
        If a selected command is missing.
    """
    scripts = Path(sys.executable).parent
    required = ["supervisor", "status", "rustc", "rustdoc"]
    if options.history:
        required.append("outcome-archive")
    for name in required:
        executable = scripts / f"build-limits-{name}"
        if not executable.is_file() or not os.access(executable, os.X_OK):
            message = f"Reinstall Buildlimits, missing executable {executable}"
            raise SetupError(message)


def _check_host(options: argparse.Namespace) -> None:
    """Check prerequisites before writing, including e.g. Guildmaster access.

    Raises
    ------
    SetupError
        If a required host resource is unavailable.
    """
    runtime = runtime_dir().parent
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    _check_scripts(options)
    if not Path("/sys/fs/cgroup/cgroup.controllers").is_file():
        message = "Enable cgroup v2 before installing Buildlimits"
    elif not (runtime / "systemd/private").is_socket():
        message = "Start the systemd user manager and check XDG_RUNTIME_DIR"
    elif hard != resource.RLIM_INFINITY and hard < _NOFILE:
        message = f"Raise the user manager hard LimitNOFILE to {_NOFILE}"
    elif options.guildmaster and not (
        options.guildmaster.is_char_device()
        and os.access(options.guildmaster, os.R_OK | os.W_OK)
    ):
        message = f"Check Guildmaster device and access: {options.guildmaster}"
    elif options.kache and not options.kache.is_socket():
        message = f"Start the external kache daemon at {options.kache}"
    else:
        return
    raise SetupError(message)


def _install(files: dict[Path, str]) -> None:
    """Publish complete files without replacing any destination, even on races.

    For example a second identical invocation leaves all inodes unchanged.

    Raises
    ------
    SetupError
        For a conflicting file or drop-in.
    """
    units = next(path.parent for path in files if path.suffix == ".service")
    for name in (_CACHE, f"{_ARCHIVE}.service", f"{_ARCHIVE}.timer"):
        existing = units / name
        if existing not in files and existing.exists(follow_symlinks=False):
            message = f"Review existing optional unit before migration: {existing}"
            raise SetupError(message)
    missing = {}
    for path, content in files.items():
        if path.is_symlink() or path.with_name(path.name + ".d").exists():
            message = f"Review symlink or drop-ins for {path}"
            raise SetupError(message)
        if not path.exists():
            missing[path] = content
        elif not path.is_file() or path.read_bytes() != content.encode():
            message = f"Conflicting {path}. Quiesce builds and migrate manually"
            raise SetupError(message)
    for path, content in missing.items():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as directory:
            staged = Path(directory) / path.name
            staged.write_bytes(content.encode())
            staged.chmod(0o600)
            path.hardlink_to(staged)


def main(argv: cabc.Sequence[str] | None = None) -> int:
    """Preview or explicitly install files without changing manager state.

    For example, build-limits-setup --render prints the local configuration.

    Returns
    -------
    int
        Zero on success, two on a provisioning error.
    """
    options = _arguments(argv)
    try:
        files = _render(options)
        if options.apply:
            _check_host(options)
            _install(files)
            print("Run systemctl --user daemon-reload and verify units before enabling")
        else:
            for path, content in files.items():
                print(f"# {path}\n{content}")
    except (OSError, SetupError) as error:
        print(f"build-limits-setup: {error}", file=sys.stderr)
        return 2
    return 0
