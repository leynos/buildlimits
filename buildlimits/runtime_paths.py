"""Resolve per-user runtime paths shared by adapters and the supervisor.

Configuration re-exports these functions so existing callers use the same
socket override and runtime directory defaults as the service.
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
