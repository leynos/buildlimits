"""Translate wire output paths and request paths into domain directory values."""

from pathlib import PurePosixPath

from buildlimits.kache_values import OutputDirectory


def output_directory(path: str, *, is_file: bool = False) -> OutputDirectory:
    """Normalize a request directory or rebuilt file's parent.

    Parameters
    ----------
    path : str
        A request output directory, or one rebuilt path when ``is_file`` is true.
    is_file : bool
        Whether ``path`` names a rebuilt output file.

    Returns
    -------
    OutputDirectory
        The normalized request or rebuilt-output parent directory.

    Examples
    --------
    >>> output_directory("/o1//")
    '/o1'
    >>> output_directory("/o1//libx.rlib", is_file=True)
    '/o1'
    >>> output_directory("/libx.rlib", is_file=True)
    '/'
    """
    parsed = PurePosixPath(path)
    return OutputDirectory(str(parsed.parent if is_file else parsed))
