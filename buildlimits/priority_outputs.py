"""Check lexical confinement of declared feature-probe outputs.

The priority adapter supplies destinations after parsing compiler options.
Request paths belong to the caller, so this check never consults the
supervisor's filesystem or follows symbolic links.
"""

from pathlib import PurePosixPath


def confined_outputs(destinations: list[str], out_dir: str, cwd: str) -> bool:
    """Check all declared output destinations lexically.

    Returns
    -------
    bool
        Whether a build directory is known and every stated output stays
        there or goes to stdout. For example, ``-o -`` writes to stdout.

    Examples
    --------
    >>> confined_outputs(["-", "out/result"], "out", "/work")
    True
    >>> confined_outputs(["out/../result"], "out", "/work")
    False
    """
    if not out_dir or not destinations:
        return False
    base = _absolute(out_dir, cwd)
    return all(
        path == "-" or _is_under(_absolute(path, cwd), base) for path in destinations
    )


def _is_under(path: PurePosixPath, base: PurePosixPath) -> bool:
    """Check normalized ancestry, treating either POSIX root as the root.

    Returns
    -------
    bool
        Whether the path is the base or one of its descendants.
    """
    if base.parent == base:
        return path.is_absolute() if base.is_absolute() else path == base
    return path.is_relative_to(base)


def _absolute(path: str, cwd: str) -> PurePosixPath:
    """Collapse parent steps lexically without crossing the request root.

    Returns
    -------
    PurePosixPath
        The normalized path after joining with the supplied working directory.
    """
    joined = PurePosixPath(cwd, path)
    # Pure paths preserve parent steps because a component could be a
    # symlink. Here the contract is lexical and the filesystem is off limits.
    parts: list[str] = []
    for part in joined.parts:
        can_step_back = bool(parts) and parts[-1] != ".."
        if part != ".." or not can_step_back:
            parts.append(part)
        elif parts[-1] != joined.anchor:
            parts.pop()
    return PurePosixPath(*parts)
