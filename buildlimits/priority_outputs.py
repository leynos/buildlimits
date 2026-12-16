"""Check lexical confinement of declared feature-probe outputs.

The priority adapter supplies destinations after parsing compiler options.
Request paths belong to the caller, so this check never consults the
supervisor's filesystem or follows symbolic links.
"""

import posixpath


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


def _is_under(path: str, base: str) -> bool:
    """Report whether a normalized path is the base or lies beneath it.

    Returns
    -------
    bool
        Whether ``path`` equals ``base`` or has it as a directory prefix.
    """
    return path == base or path.startswith(base.rstrip("/") + "/")


def _absolute(path: str, cwd: str) -> str:
    """Resolve a path lexically, touching no filesystem.

    Returns
    -------
    str
        The normalized absolute path.
    """
    return posixpath.normpath(posixpath.join(cwd, path))
