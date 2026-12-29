"""Decode release inventories into validated values.

PEP 691 and GitHub JSON are converted to distribution identities and digests.
release_queries owns client and HTTP handling and delegates metadata validation
here before inventories reach the polling and reconciliation policies.
"""

import json
import urllib.parse as urlparse

from scripts.release_assets import (
    _DIGEST_PREFIX,
    _SAFE_FILENAME,
    _SHA256,
    PypiFile,
    ReleaseAssetError,
)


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
