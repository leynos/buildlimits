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
from buildlimits.setup_manager import SetupError, check_units, manager_limits

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_ASSETS = Path(__file__).with_name("units")
_CACHE = "buildlimits-sccache.service"
_ARCHIVE = "buildlimits-outcome-archive"
_NOFILE = 65536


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

    """
    mode = _cache_mode(options)
    server, lines = _tool_options(options, mode)
    return {
        "pool": "guildmaster" if options.guildmaster else "local",
        "slots": str(options.slots),
        "cache": mode,
        "cache_unit": _CACHE if options.sccache else "",
        "server": server,
        "options": "\n".join(lines),
    }


def _tool_options(options: argparse.Namespace, mode: str) -> tuple[str, list[str]]:
    """Resolve selected tools, for example their executable TOML setting.

    Returns
    -------
    tuple[str, list[str]]

    Raises
    ------
    SetupError
    """
    lines = []
    if options.guildmaster:
        lines.append(
            f"device = {json.dumps(str(options.guildmaster), ensure_ascii=False)}"
        )
    mode = _cache_mode(options)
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
    lines.extend(_history_settings(options))
    return server, lines


def _history_settings(options: argparse.Namespace) -> list[str]:
    """Select archive settings, e.g. recording with a 30-day retention.

    Returns
    -------
    list[str]
    """
    if options.history:
        return [
            'cache_outcomes = "record"',
            "cache_outcomes_max_age_days = 30",
            "cache_outcomes_max_bytes = 1073741824",
        ]
    return []


def _cache_mode(options: argparse.Namespace) -> str:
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
        if not _include_asset(asset, options):
            continue
        path = config if asset.suffix == ".toml" else root / "systemd/user" / asset.name
        files[path] = Template(asset.read_text(encoding="utf-8")).substitute(fields)
    return files


def _include_asset(asset: Path, options: argparse.Namespace) -> bool:
    """Select optional templates, for example history adds an archive timer.

    Returns
    -------
    bool
    """
    if asset.name == _CACHE:
        return options.sccache
    if asset.stem == _ARCHIVE:
        return options.history
    return True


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
        if not _is_executable(executable):
            message = f"Reinstall Buildlimits, missing executable {executable}"
            raise SetupError(message)


def _is_executable(path: Path) -> bool:
    """Check a command file, for example requiring an executable supervisor.

    Returns
    -------
    bool
    """
    return path.is_file() and os.access(path, os.X_OK)


def _check_host(options: argparse.Namespace, files: dict[Path, str]) -> None:
    """Check prerequisites before writing, including e.g. Guildmaster access.

    Raises
    ------
    SetupError
        If a required host resource is unavailable.
    """
    runtime = runtime_dir().parent
    hard, paths = manager_limits()
    check_units(paths, files, _ASSETS)
    _check_scripts(options)
    problem = _host_problem(options, runtime, hard)
    if problem:
        raise SetupError(problem)


def _host_problem(options: argparse.Namespace, runtime: Path, hard: int) -> str | None:
    """Find the first host issue, for example reporting unavailable cgroups.

    Returns
    -------
    str | None
    """
    problem = _base_host_problem(runtime, hard)
    if problem:
        return problem
    if options.guildmaster:
        device = options.guildmaster
        if not (device.is_char_device() and os.access(device, os.R_OK | os.W_OK)):
            return f"Check Guildmaster device and access: {device}"
    if options.kache and not options.kache.is_socket():
        return f"Start the external kache daemon at {options.kache}"
    return None


def _base_host_problem(runtime: Path, hard: int) -> str | None:
    """Check shared host prerequisites, for example cgroup v2 availability.

    Returns
    -------
    str | None
    """
    if not Path("/sys/fs/cgroup/cgroup.controllers").is_file():
        return "Enable cgroup v2 before installing Buildlimits"
    problem = _manager_problem(runtime)
    if problem:
        return problem
    if hard != resource.RLIM_INFINITY and hard < _NOFILE:
        return f"Raise the user manager hard LimitNOFILE to {_NOFILE}"
    return None


def _manager_problem(runtime: Path) -> str | None:
    """Check systemd access, e.g. report XDG_RUNTIME_DIR when unavailable.

    Returns
    -------
    str | None
    """
    if not (runtime / "systemd/private").is_socket():
        return "Start the systemd user manager and check XDG_RUNTIME_DIR"
    return None


def _install(files: dict[Path, str]) -> None:
    """Publish complete files without replacing any destination, even on races.

    For example a second identical invocation leaves all inodes unchanged.
    """
    units = next(path.parent for path in files if path.suffix == ".service")
    _check_optional_units(units, files)
    missing = {
        path: content
        for path, content in files.items()
        if _needs_install(path, content)
    }
    for path, content in missing.items():
        _publish_file(path, content)


def _publish_file(path: Path, content: str) -> None:
    """Publish one staged file, for example linking it atomically at destination."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / path.name
        staged.write_bytes(content.encode())
        staged.chmod(0o600)
        path.hardlink_to(staged)


def _check_optional_units(units: Path, files: dict[Path, str]) -> None:
    """Reject unmanaged optional units before writes, for example an old timer.

    Raises
    ------
    SetupError
    """
    for name in (_CACHE, f"{_ARCHIVE}.service", f"{_ARCHIVE}.timer"):
        existing = units / name
        if existing not in files and existing.exists(follow_symlinks=False):
            message = f"Review existing optional unit before migration: {existing}"
            raise SetupError(message)


def _needs_install(path: Path, content: str) -> bool:
    """Validate one destination, for example accepting an identical file.

    Returns
    -------
    bool

    Raises
    ------
    SetupError
    """
    if path.is_symlink() or path.with_name(path.name + ".d").exists():
        message = f"Review symlink or drop-ins for {path}"
        raise SetupError(message)
    if not path.exists():
        return True
    if _matches_file(path, content):
        return False
    message = f"Conflicting {path}. Quiesce builds and migrate manually"
    raise SetupError(message)


def _matches_file(path: Path, content: str) -> bool:
    """Compare installed content, for example preserving an identical file.

    Returns
    -------
    bool
    """
    return path.is_file() and path.read_bytes() == content.encode()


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
            _check_host(options, files)
            _install(files)
            print("Run systemctl --user daemon-reload and verify units before enabling")
        else:
            for path, content in files.items():
                print(f"# {path}\n{content}")
    except (OSError, SetupError) as error:
        print(f"build-limits-setup: {error}", file=sys.stderr)
        return 2
    return 0
