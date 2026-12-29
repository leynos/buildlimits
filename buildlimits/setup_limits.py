"""Read the identified user manager's kernel descriptor ceiling.

setup_activation supplies validated bus identity after registration. This query
only invokes its injected kernel reader and performs no bus calls or retries.
"""

import resource
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def manager_limits(
    pid: int, roots: list[str], prlimit: cabc.Callable[[int, int], tuple[int, int]]
) -> tuple[int, list[Path]]:
    """Read the supplied process's hard descriptor ceiling.

    Returns
    -------
    tuple[int, list[Path]]
        Hard ceiling and unit search paths in their original order.

    Raises
    ------
    OSError
        If filesystem or kernel inspection fails.
    """  # ruff: ignore[extraneous-docstring-exception] - called readers raise these errors.
    return prlimit(pid, resource.RLIMIT_NOFILE)[1], [Path(root) for root in roots]


def supports_descriptors(hard: int, minimum: int) -> bool:
    """Interpret the kernel ceiling, e.g. infinity permits any minimum.

    Returns
    -------
    bool
        Whether the manager can grant the requested descriptor count.
    """
    return hard == resource.RLIM_INFINITY or hard >= minimum
