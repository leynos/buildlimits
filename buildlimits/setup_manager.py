"""Read-only bus and kernel preflight for standalone setup.

setup_cli composes the readers passed to host_probe. Its HostProbe retains
resource observations and an explicit apply-only activation command.
setup_activation owns cold-registration retries and setup_limits reads kernel
descriptor ceilings. Local probes establish resource kinds.
setup_conflicts and setup_prerequisites interpret the
resulting evidence separately. SetupError preserves actionable failures.
"""

import dataclasses as dc
import os
import stat
import typing as typ
from functools import partial

from buildlimits.config import runtime_dir
from buildlimits.setup_activation import activate_and_read_limits
from buildlimits.setup_contract import SetupError

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.systemd import Runner


@dc.dataclass(frozen=True, slots=True)
class HostProbe:
    """Standalone prerequisites sampled before publishing any files."""

    has_controllers: bool
    has_manager_socket: bool
    activate_and_read_limits: cabc.Callable[[], tuple[int, list[Path]]]
    device_ready: cabc.Callable[[Path], bool]
    is_socket: cabc.Callable[[Path], bool]


class ProbeInputs(typ.TypedDict, total=False):
    """Optional readers and resource path accepted by host_probe."""

    controllers: Path
    observe: cabc.Callable[[Path], int]
    access: cabc.Callable[[Path, int], bool]
    runner: Runner
    prlimit: cabc.Callable[[int, int], tuple[int, int]]
    sleep: cabc.Callable[[float], None]
    retry_delays: cabc.Sequence[float]


def host_probe(
    env: cabc.Mapping[str, str], **inputs: typ.Unpack[ProbeInputs]
) -> HostProbe:
    """Select the local probes, e.g. the caller's user manager socket.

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
        has_controllers=_kind(controllers, stat.S_ISREG, observe),
        has_manager_socket=_kind(private, stat.S_ISSOCK, observe),
        activate_and_read_limits=partial(
            activate_and_read_limits,
            runner=inputs["runner"],
            prlimit=inputs["prlimit"],
            sleep=inputs["sleep"],
            retry_delays=inputs["retry_delays"],
        ),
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
