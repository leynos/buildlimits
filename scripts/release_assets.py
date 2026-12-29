"""Release inventory values and pure filename and digest contracts.

Filename rules validate the build pair without filesystem reads. The file
adapter collects directory entries and invokes those rules before composition
plans recovery. Transport parsing lives in release_metadata.
"""

import dataclasses as dc
import re
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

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


def _require_known_distribution_names(names: tuple[str, ...]) -> None:
    """Reject unknown filenames, e.g. a text file cannot join a release pair.

    Raises
    ------
    ReleaseAssetError
        If empty or carrying a name outside the distribution contract.
    """
    if not names:
        msg = "refusing an empty release artefact set"
        raise ReleaseAssetError(msg)
    unknown = [
        name
        for name in names
        if not (_SAFE_FILENAME.fullmatch(name) and name.endswith((".whl", ".tar.gz")))
    ]
    if unknown:
        msg = f"refusing unknown release entries: {unknown}"
        raise ReleaseAssetError(msg)


def require_distribution_names(names: tuple[str, ...]) -> tuple[str, ...]:
    """Validate a filename inventory, e.g. one wheel and sdist are accepted.

    Returns
    -------
    tuple[str, ...]
        Sorted wheels followed by exactly one source archive.

    Raises
    ------
    ReleaseAssetError
        If empty, unsafe or missing either archive format.
    """
    _require_known_distribution_names(names)
    wheels = tuple(sorted(name for name in names if name.endswith(".whl")))
    sdists = tuple(name for name in names if name.endswith(".tar.gz"))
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
