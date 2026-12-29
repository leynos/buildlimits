"""Release inventory values and pure filename and digest contracts.

Filesystem collection validates the build pair before the composition root
plans publication. Transport parsing and file hashing live in release_metadata
and release_files respectively.
"""

import dataclasses as dc
import re
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

_SAFE_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.IGNORECASE)
_DIGEST_PREFIX = "sha256:"


class ReleaseAssetError(ValueError):
    """Raised when release artefacts or destination metadata are invalid.

    Examples
    --------
    >>> error = ReleaseAssetError("wheel digest differs")
    >>> str(error)
    'wheel digest differs'
    """


@dc.dataclass(frozen=True, slots=True)
class PypiFile:
    """One file listed by the PyPI Simple API.

    Parameters
    ----------
    sha256 : str
        Lowercase hexadecimal SHA-256 digest.
    url : str
        Absolute HTTPS URL for the file bytes.

    Examples
    --------
    >>> entry = PypiFile("a" * 64, "https://files.pythonhosted.org/pkg.whl")
    >>> entry.url.endswith("pkg.whl")
    True
    """

    sha256: str
    url: str


def _is_distribution_entry(entry: Path) -> bool:
    """Recognize safe regular distribution files in a build directory.

    Returns
    -------
    bool
    """
    return (
        entry.is_file()
        and bool(_SAFE_FILENAME.fullmatch(entry.name))
        and entry.name.endswith((".whl", ".tar.gz"))
    )


def _distribution_entries(directory: Path) -> list[Path]:
    """Read and validate the entries in a distribution directory.

    Returns
    -------
    list[Path]

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    if not directory.is_dir():
        msg = f"distribution directory does not exist: {directory}"
        raise ReleaseAssetError(msg)

    entries = sorted(directory.iterdir(), key=lambda entry: entry.name)
    if not entries:
        msg = "refusing an empty release artefact set"
        raise ReleaseAssetError(msg)

    unknown = [entry.name for entry in entries if not _is_distribution_entry(entry)]
    if unknown:
        msg = f"refusing unknown release entries: {unknown}"
        raise ReleaseAssetError(msg)

    return entries


def collect_distributions(directory: Path) -> tuple[Path, ...]:
    """Collect every wheel and exactly one source archive from ``directory``.

    Any other entry is rejected. A release must contain at least one wheel and
    exactly one ``.tar.gz`` source distribution.

    Parameters
    ----------
    directory : pathlib.Path
        Directory containing only the build's release distributions.

    Returns
    -------
    tuple[pathlib.Path, ...]
        Sorted wheel paths followed by the single source archive.

    Raises
    ------
    ReleaseAssetError
        If the directory is empty, contains unknown entries, has no wheel, or
        does not contain exactly one source archive.

    Examples
    --------
    >>> from pathlib import Path
    >>> from tempfile import TemporaryDirectory
    >>> with TemporaryDirectory() as temporary_directory:
    ...     directory = Path(temporary_directory)
    ...     (directory / "buildlimits-1.0.0-py3-none-any.whl").touch()
    ...     (directory / "buildlimits-1.0.0.tar.gz").touch()
    ...     [path.name for path in collect_distributions(directory)]
    ['buildlimits-1.0.0-py3-none-any.whl', 'buildlimits-1.0.0.tar.gz']
    """
    entries = _distribution_entries(directory)
    wheels = tuple(entry for entry in entries if entry.name.endswith(".whl"))
    sdists = tuple(entry for entry in entries if entry.name.endswith(".tar.gz"))
    if not wheels:
        msg = "release artefacts must include at least one wheel"
        raise ReleaseAssetError(msg)
    if len(sdists) != 1:
        msg = f"expected exactly one source distribution, found {len(sdists)}"
        raise ReleaseAssetError(msg)
    return (*wheels, sdists[0])


def missing_names(
    expected: cabc.Iterable[str], present: cabc.Collection[str]
) -> list[str]:
    """Return expected filenames absent from a destination, in sorted order.

    Parameters
    ----------
    expected : collections.abc.Iterable[str]
        Filenames that the destination should contain.
    present : collections.abc.Collection[str]
        Filenames already held by the destination.

    Returns
    -------
    list[str]
        Expected filenames absent from the destination, sorted by name.

    Examples
    --------
    >>> missing_names(["wheel.whl", "source.tar.gz"], {"wheel.whl"})
    ['source.tar.gz']
    """
    return sorted(set(expected) - set(present))
