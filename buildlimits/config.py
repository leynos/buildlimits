"""Supervisor configuration and the runtime paths the adapters share.

The role writes optional settings to ``~/.config/buildlimits/supervisor.toml``.
Adapters read only ``BUILD_LIMITS_SOCKET`` and ``BUILD_LIMITS_HEARTBEAT_SECS``.
Sockets live under ``$XDG_RUNTIME_DIR`` to fit the Unix path limit.
"""

import dataclasses as dc
import os
import tomllib
import typing as typ
from pathlib import Path

from buildlimits import settings
from buildlimits.settings import ConfigError as ConfigError
from buildlimits.settings import validate as validate

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def runtime_dir(env: cabc.Mapping[str, str] = os.environ) -> Path:
    """Locate the per-user runtime directory for the supervisor's sockets.

    Parameters
    ----------
    env : Mapping[str, str]
        The environment to consult.

    Returns
    -------
    Path
        ``$XDG_RUNTIME_DIR/buildlimits``, or ``/run/user/<uid>/buildlimits``
        when the variable is unset, as it can be in agent subprocesses.
    """
    base = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(base) / "buildlimits"


def supervisor_socket(env: cabc.Mapping[str, str] = os.environ) -> Path:
    """Locate the supervisor's socket.

    Parameters
    ----------
    env : Mapping[str, str]
        The environment to consult.

    Returns
    -------
    Path
        ``BUILD_LIMITS_SOCKET`` when set, otherwise the default path.
    """
    override = env.get("BUILD_LIMITS_SOCKET")
    return Path(override) if override else runtime_dir(env) / "supervisor.sock"


@dc.dataclass(frozen=True, slots=True)
class SupervisorConfig(settings.Settings):
    """Supply runtime paths for callers constructing settings on the host."""

    socket_path: Path = dc.field(default_factory=supervisor_socket)
    lock_path: Path = dc.field(
        default_factory=lambda: runtime_dir() / "supervisor.lock"
    )
    sccache_socket: Path = dc.field(
        default_factory=lambda: runtime_dir() / "sccache.sock"
    )
    recovery_marker: Path = dc.field(
        default_factory=lambda: runtime_dir() / "cache-recovery"
    )


def load(path: Path | None, *, header_floor: int | None = None) -> SupervisorConfig:
    """Load the supervisor configuration.

    Parameters
    ----------
    path : Path | None
        The TOML file, or ``None`` for defaults only. A missing file also
        yields the defaults.
    header_floor : int | None
        The encoder's smallest replacement header, or None to omit its rule.

    Returns
    -------
    SupervisorConfig
        The validated configuration.

    Raises
    ------
    ConfigError
        If the file is malformed or a value is out of range.

    Examples
    --------
    >>> load(None).cache_mode
    'sccache'
    """
    if path is None:
        return validate(SupervisorConfig(), header_floor=header_floor)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        msg = f"cannot read {path}: {error}"
        raise ConfigError(msg) from error
    try:
        return validate(from_mapping(raw), header_floor=header_floor)
    except ConfigError as error:
        msg = f"invalid configuration {path}: {error}"
        raise ConfigError(msg) from error


def from_mapping(raw: cabc.Mapping[str, object]) -> SupervisorConfig:
    """Build a configuration from parsed TOML.

    Parameters
    ----------
    raw : Mapping[str, object]
        The parsed document.

    Returns
    -------
    SupervisorConfig
        The configuration, not yet validated.

    Examples
    --------
    >>> from_mapping({"slots": 3}).slots
    3
    """
    return settings.from_mapping(raw, SupervisorConfig())
