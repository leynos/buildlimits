"""Read containment membership without treating an unreadable scope as empty.

The status query needs a complete membership scan. Poll-time diagnostics retain
an earlier observation if this read fails, and report the failure explicitly.
"""

import typing as typ
from pathlib import Path

from buildlimits.cache_backend import CacheError

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def membership(
    slice_dir: Path, admitted: cabc.Iterable[Path]
) -> tuple[list[int], set[int]]:
    """Read slice members before covered scopes, e.g. before stray subtraction.

    Returns
    -------
    tuple[list[int], set[int]]
        All visible members and those covered by held groups.

    Raises
    ------
    CacheError
        When any control-group membership cannot be read.
    """
    try:
        members = _members(slice_dir)
        covered = {pid for scope in admitted for pid in _members(scope)}
    except OSError as error:
        message = f"cannot read cache containment: {error}"
        raise CacheError(message) from error
    return members, covered


def _members(directory: Path) -> list[int]:
    """Read every membership file with explicit traversal failure.

    Returns
    -------
    list[int]
        Processes read in sorted membership-path order.
    """
    paths = sorted(
        path / "cgroup.procs"
        for path, _, _files in directory.walk(on_error=_unreadable)
    )
    return [
        int(pid) for path in paths for pid in path.read_text(encoding="ascii").split()
    ]


def _unreadable(error: OSError) -> typ.Never:
    """Propagate the original directory traversal failure."""
    raise error


def is_cache_process(pid: int, names: cabc.Container[str]) -> bool:
    """Identify a surviving process, e.g. a wrapper or its engine executable.

    Returns
    -------
    bool
        Whether the executable matches, or false if the process has exited.

    Raises
    ------
    CacheError
        When executable identity cannot be read.
    """
    try:
        target = Path(f"/proc/{pid}/exe").readlink()
    except FileNotFoundError, ProcessLookupError:
        return False
    except OSError as error:
        message = f"cannot identify cache process {pid}: {error}"
        raise CacheError(message) from error
    return target.name.removesuffix(" (deleted)") in names
