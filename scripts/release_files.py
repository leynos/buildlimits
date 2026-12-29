"""Read file digests at the release filesystem boundary.

sha256_file streams an archive into SHA-256. The recovery adapter and CLI use
its digest as an input to value-based comparisons in release_digests.
"""

import hashlib
import typing as typ

from scripts.release_assets import ReleaseAssetError, require_distribution_names

if typ.TYPE_CHECKING:
    from pathlib import Path


def sha256_file(path: Path) -> str:
    """Return a file's SHA-256 hex digest without loading it all at once.

    Parameters
    ----------
    path : pathlib.Path
        File to hash.

    Returns
    -------
    str
        Lowercase hexadecimal SHA-256 digest.

    Examples
    --------
    >>> from pathlib import Path
    >>> from tempfile import TemporaryDirectory
    >>> with TemporaryDirectory() as temporary_directory:
    ...     path = Path(temporary_directory) / "release.whl"
    ...     _ = path.write_bytes(b"release")
    ...     sha256_file(path)
    'a4d451ec23463726f72c43d64c710968f6b602cd653b4de8adee1b556240a829'
    """
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def collect_distributions(directory: Path) -> tuple[Path, ...]:
    """Read build files, e.g. one wheel and sdist yield their sorted paths.

    Returns
    -------
    tuple[Path, ...]
        The validated archive pair.

    Raises
    ------
    ReleaseAssetError
        If the directory is absent, contains nonfiles or has invalid names.
    """
    if not directory.is_dir():
        msg = f"distribution directory does not exist: {directory}"
        raise ReleaseAssetError(msg)
    entries = sorted(directory.iterdir(), key=lambda entry: entry.name)
    nonfiles = [entry.name for entry in entries if not entry.is_file()]
    if nonfiles:
        msg = f"refusing unknown release entries: {nonfiles}"
        raise ReleaseAssetError(msg)
    names = require_distribution_names(tuple(entry.name for entry in entries))
    return tuple(directory / name for name in names)
