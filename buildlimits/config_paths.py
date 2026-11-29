"""The runtime paths the adapters and the supervisor share.

Sockets live under ``$XDG_RUNTIME_DIR`` because Unix socket paths are limited
to about 108 bytes. The helpers stay out of :mod:`buildlimits.config` so that
the configuration loader stays inside the project's file-length limit; the
loader imports them for its defaults, and the adapters import the socket
helper directly.
"""

import os
import typing as typ
from pathlib import Path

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
