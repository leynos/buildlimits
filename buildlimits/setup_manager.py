"""Construct deferred read-only resource observations for standalone setup.

Every HostProbe observation runs when its named callable is invoked during
preflight. Constructing the probe performs no resource reads. Activation is a
separate apply dependency owned by setup_activation and composed by setup_cli.
Filesystem conflicts and prerequisite messages have separate modules.
"""

import dataclasses as dc
import os
import stat
import typing as typ
from functools import partial

from buildlimits.config import runtime_dir
from buildlimits.setup_contract import SetupError

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path


@dc.dataclass(frozen=True, slots=True)
class HostProbe:
    """Deferred read-only resource observations used by explicit preflight.

    Each of has_controllers, has_manager_socket, device_ready and is_socket
    performs inspection when called. Missing resources return False.

    Raises
    ------
    SetupError
        Any observation can fail if filesystem inspection is denied.
    """

    # Each reader raises SetupError when inspection fails.
    has_controllers: cabc.Callable[[], bool]
    has_manager_socket: cabc.Callable[[], bool]
    device_ready: cabc.Callable[[Path], bool]
    is_socket: cabc.Callable[[Path], bool]


class ProbeInputs(typ.TypedDict, total=False):
    """Optional readers and resource path accepted by host_probe."""

    controllers: Path
    observe: cabc.Callable[[Path], int]
    access: cabc.Callable[[Path, int], bool]


def host_probe(
    env: cabc.Mapping[str, str], **inputs: typ.Unpack[ProbeInputs]
) -> HostProbe:
    """Construct deferred resource readers without sampling them.

    Controller, manager-socket, device and backend-socket observations all
    follow the same deferred timing. Apply preflight invokes them explicitly.

    Returns
    -------
    HostProbe
        Prerequisites for this invocation.
    """
    controllers = inputs["controllers"]
    observe = inputs["observe"]
    access = inputs["access"]
    private = runtime_dir(env).parent / "systemd/private"
    return HostProbe(
        has_controllers=partial(_kind, controllers, stat.S_ISREG, observe),
        has_manager_socket=partial(_kind, private, stat.S_ISSOCK, observe),
        device_ready=partial(_device_ready, observe=observe, access=access),
        is_socket=partial(_kind, kind=stat.S_ISSOCK, observe=observe),
    )


def _device_ready(
    path: Path,
    *,
    observe: cabc.Callable[[Path], int] = lambda item: item.stat().st_mode,
    access: cabc.Callable[[Path, int], bool] = os.access,
) -> bool:
    """Check access to a character device, e.g. the Guildmaster pool.

    Returns
    -------
    bool
    """
    return _kind(path, stat.S_ISCHR, observe) and access(path, os.R_OK | os.W_OK)


def _kind(
    path: Path,
    kind: cabc.Callable[[int], bool],
    observe: cabc.Callable[[Path], int],
) -> bool:
    """Classify a resource while preserving actionable inspection failures.

    Returns
    -------
    bool
        False for an absent resource or a different resource kind.

    Raises
    ------
    SetupError
        When access to the resource cannot be established.
    """
    try:
        return kind(observe(path))
    except FileNotFoundError:
        return False
    except OSError as error:
        message = f"Cannot inspect setup resource {path}: {error}"
        raise SetupError(message) from error
