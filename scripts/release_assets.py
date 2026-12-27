"""Shared data and validation helpers for release distributions.

`collect_distributions` checks the wheel and source archive inventory;
`parse_pep691_index` and `parse_github_asset_digests` normalize remote
inventories; `missing_names` compares them. `sha256_file` reads candidate
bytes. `release_commands`, `release_digests`, `release_inventory`,
`release_recovery`, and `release_assets_cli` reuse these contracts; this module
does not issue external commands.
"""

import dataclasses as dc
import hashlib
import json
import re
import typing as typ
import urllib.parse as urlparse

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

_SAFE_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.IGNORECASE)
_DIGEST_PREFIX = "sha256:"


class ReleaseAssetError(ValueError):
    """Raised when release artefacts or destination metadata are invalid."""


@dc.dataclass(frozen=True, slots=True)
class PypiFile:
    """One file listed by the PyPI Simple API.

    Parameters
    ----------
    sha256 : str
        Lowercase hexadecimal SHA-256 digest.
    url : str
        Absolute HTTPS URL for the file bytes.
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


def parse_pep691_index(body: str, index_url: str) -> dict[str, PypiFile]:
    """Parse a PEP 691 JSON Simple index into filename, digest, and URL data.

    Parameters
    ----------
    body : str
        JSON response body from the project Simple index.
    index_url : str
        URL of the index, used to resolve relative file URLs.

    Returns
    -------
    dict[str, PypiFile]
        Each listed filename mapped to its SHA-256 digest and download URL.

    Raises
    ------
    ReleaseAssetError
        If the response is malformed or a file lacks a safe name, SHA-256
        digest, or download URL.

    Examples
    --------
    >>> body = '{"files":[{"filename":"buildlimits-1.0.0.tar.gz",'
    >>> body += '"hashes":{"sha256":"' + "a" * 64 + '"},'
    >>> body += '"url":"https://files.pythonhosted.org/buildlimits-1.0.0.tar.gz"}]}'
    >>> index = parse_pep691_index(body, "https://pypi.org/simple/buildlimits/")
    >>> index["buildlimits-1.0.0.tar.gz"].sha256
    'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
    """
    try:
        document = json.loads(body)
    except json.JSONDecodeError as error:
        msg = f"PyPI Simple index is not valid JSON: {error}"
        raise ReleaseAssetError(msg) from error
    match document:
        case {"files": list() as entries}:
            pass
        case dict():
            msg = "PyPI Simple index must contain a files array"
            raise ReleaseAssetError(msg)
        case _:
            msg = "PyPI Simple index must be a JSON object"
            raise ReleaseAssetError(msg)

    files: dict[str, PypiFile] = {}
    for entry in entries:
        filename, file = _parse_pep691_file(entry, index_url)
        if filename in files:
            msg = f"PyPI Simple index repeats filename {filename!r}"
            raise ReleaseAssetError(msg)
        files[filename] = file
    return files


def _parse_pep691_file(entry: object, index_url: str) -> tuple[str, PypiFile]:
    """Validate and normalize one PEP 691 file entry.

    Returns
    -------
    tuple[str, PypiFile]

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    match entry:
        case {
            "filename": str() as filename,
            "hashes": {"sha256": str() as digest},
            "url": str() as relative_url,
        }:
            pass
        case dict():
            msg = "PyPI Simple index file entry is missing required fields"
            raise ReleaseAssetError(msg)
        case _:
            msg = "PyPI Simple index file entries must be objects"
            raise ReleaseAssetError(msg)

    if not _SAFE_FILENAME.fullmatch(filename):
        msg = "PyPI Simple index has an unsafe filename"
        raise ReleaseAssetError(msg)
    match digest:
        case str() if _SHA256.fullmatch(digest):
            pass
        case _:
            msg = f"PyPI Simple index has an invalid SHA-256 digest for {filename}"
            raise ReleaseAssetError(msg)
    url = urlparse.urljoin(index_url, relative_url)
    if not url.startswith("https://"):
        msg = f"PyPI file URL must use HTTPS: {url!r}"
        raise ReleaseAssetError(msg)
    return filename, PypiFile(digest.lower(), url)


def parse_github_asset_digests(body: str) -> dict[str, str | None]:
    """Parse ``gh release view --json assets`` into digest entries.

    Parameters
    ----------
    body : str
        JSON response containing an ``assets`` array.

    Returns
    -------
    dict[str, str or None]
        Each safe asset name mapped to its lowercase SHA-256 digest, or
        ``None`` when GitHub did not provide a SHA-256 digest.

    Raises
    ------
    ReleaseAssetError
        If the response is malformed or repeats an asset name.

    Examples
    --------
    >>> body = '{"assets":[{"name":"buildlimits-1.0.0.tar.gz",'
    >>> body += '"digest":"sha256:' + "b" * 64 + '"}]}'
    >>> parse_github_asset_digests(body)["buildlimits-1.0.0.tar.gz"]
    'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
    """
    try:
        document = json.loads(body)
    except json.JSONDecodeError as error:
        msg = f"GitHub release assets are not valid JSON: {error}"
        raise ReleaseAssetError(msg) from error
    match document:
        case {"assets": list() as entries}:
            pass
        case dict():
            msg = "GitHub release response must contain an assets array"
            raise ReleaseAssetError(msg)
        case _:
            msg = "GitHub release response must be a JSON object"
            raise ReleaseAssetError(msg)

    assets: dict[str, str | None] = {}
    for asset in entries:
        name, digest = _parse_github_asset(asset)
        if name in assets:
            msg = f"GitHub release repeats asset name {name!r}"
            raise ReleaseAssetError(msg)
        assets[name] = digest
    return assets


def _parse_github_asset(asset: object) -> tuple[str, str | None]:
    """Validate one GitHub asset and normalize its optional digest.

    Returns
    -------
    tuple[str, str | None]

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    match asset:
        case {"name": str() as name, "digest": digest}:
            pass
        case {"name": str() as name}:
            digest = None
        case dict():
            msg = "GitHub release asset is missing a valid name"
            raise ReleaseAssetError(msg)
        case _:
            msg = "GitHub release asset entries must be objects"
            raise ReleaseAssetError(msg)
    if not _SAFE_FILENAME.fullmatch(name):
        msg = "GitHub release has an unsafe asset name"
        raise ReleaseAssetError(msg)
    parsed = _parse_github_digest(digest)
    if parsed is None:
        msg = f"missing or invalid GitHub digest for {name}"
        raise ReleaseAssetError(msg)
    return name, parsed


def _parse_github_digest(digest: object) -> str | None:
    """Return a valid SHA-256 hex digest from GitHub's ``sha256:`` form.

    Returns
    -------
    str | None
    """
    match digest:
        case str() as value if value.startswith(_DIGEST_PREFIX):
            value = value.removeprefix(_DIGEST_PREFIX)
            return value.lower() if _SHA256.fullmatch(value) else None
        case _:
            return None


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
