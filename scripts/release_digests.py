"""Compare candidate release digests with PyPI's canonical inventory.

`digest_mismatches` compares named digest mappings. The require functions
reject local, draft and published digest mismatches.
They consume mappings of digest values and release_assets.PypiFile records;
`release_assets_cli` uses the checks before upload and final publication.
"""

import typing as typ

from scripts.release_assets import PypiFile, ReleaseAssetError

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def digest_mismatches(
    expected: cabc.Iterable[str],
    pypi_files: cabc.Mapping[str, PypiFile],
    candidate_assets: cabc.Mapping[str, str | None],
    candidate_name: str = "GitHub Release",
) -> list[str]:
    """Describe missing or differing candidate digests against PyPI.

    Parameters
    ----------
    expected : collections.abc.Iterable[str]
        Distribution filenames that the release must contain.
    pypi_files : collections.abc.Mapping[str, PypiFile]
        PyPI Simple index entries.
    candidate_assets : collections.abc.Mapping[str, str or None]
        Candidate destination digests, or ``None`` when absent.
    candidate_name : str, default ``"GitHub Release"``
        Destination label used in diagnostics.

    Returns
    -------
    list[str]
        Sorted diagnostic messages; an empty list means the digests agree.

    Examples
    --------
    >>> filename = "buildlimits-1.0.0.tar.gz"
    >>> canonical = {
    ...     filename: PypiFile("a" * 64, "https://files.pythonhosted.org/source")
    ... }
    >>> digest_mismatches([filename], canonical, {filename: "a" * 64})
    []
    """
    problems = []
    for name in sorted(set(expected)):
        pypi_file = pypi_files.get(name)
        if pypi_file is None:
            problems.append(f"{name} is missing from PyPI")
            continue
        candidate_digest = candidate_assets.get(name)
        if name not in candidate_assets:
            problems.append(f"{name} is missing from {candidate_name}")
        elif candidate_digest is None:
            problems.append(f"{name} has no {candidate_name} SHA-256 digest")
        elif candidate_digest != pypi_file.sha256:
            problems.append(
                f"{name} differs: PyPI sha256 {pypi_file.sha256}, "
                f"{candidate_name} sha256 {candidate_digest}"
            )
    return problems


def require_local_distribution_digests(
    local_digests: cabc.Mapping[str, str], index: cabc.Mapping[str, PypiFile]
) -> None:
    """Require local distributions to match the digests advertised by PyPI.

    Parameters
    ----------
    local_digests : collections.abc.Mapping[str, str]
        Precomputed names and digests of the local release files.
    index : collections.abc.Mapping[str, PypiFile]
        PyPI Simple-index entries for those distribution filenames.

    Raises
    ------
    ReleaseAssetError
        If any local distribution is absent from PyPI or has different bytes.

    Examples
    --------
    >>> from pathlib import Path
    >>> from scripts.release_files import sha256_file
    >>> from tempfile import TemporaryDirectory
    >>> with TemporaryDirectory() as temporary_directory:
    ...     archive = Path(temporary_directory) / "buildlimits-1.0.0.tar.gz"
    ...     _ = archive.write_bytes(b"release archive")
    ...     digest = sha256_file(archive)
    ...     index = {
    ...         archive.name: PypiFile(
    ...             digest, "https://files.pythonhosted.org/archive"
    ...         )
    ...     }
    ...     require_local_distribution_digests({archive.name: digest}, index)
    ...     print("local bytes match PyPI")
    local bytes match PyPI
    """
    names = local_digests.keys()
    problems = digest_mismatches(names, index, local_digests, "local build")
    if problems:
        msg = "local release distributions differ from PyPI: " + "; ".join(problems)
        raise ReleaseAssetError(msg)


def require_github_release_digests(
    names: cabc.Iterable[str],
    index: cabc.Mapping[str, PypiFile],
    assets: cabc.Mapping[str, str | None],
    bundle_name: str,
) -> None:
    """Require release distributions to match PyPI and the bundle to exist.

    Parameters
    ----------
    names : collections.abc.Iterable[str]
        Distribution filenames expected on both destinations.
    index : collections.abc.Mapping[str, PypiFile]
        Canonical PyPI file metadata.
    assets : collections.abc.Mapping[str, str or None]
        GitHub Release asset digests.
    bundle_name : str
        Name of the required provenance bundle.

    Raises
    ------
    ReleaseAssetError
        If a distribution differs or the bundle is absent.

    Examples
    --------
    >>> name = "buildlimits-1.0.0.tar.gz"
    >>> digest = "a" * 64
    >>> index = {
    ...     name: PypiFile(digest, "https://files.pythonhosted.org/archive")
    ... }
    >>> assets = {name: digest, "buildlimits-provenance.json": None}
    >>> require_github_release_digests(
    ...     [name], index, assets, "buildlimits-provenance.json"
    ... )
    >>> print("distribution matches and provenance bundle is present")
    distribution matches and provenance bundle is present
    """
    problems = digest_mismatches(names, index, assets)
    if problems:
        msg = "; ".join(problems)
        raise ReleaseAssetError(msg)
    if bundle_name not in assets:
        msg = f"the GitHub Release is missing {bundle_name}"
        raise ReleaseAssetError(msg)


def require_matching_digests(
    expected: cabc.Mapping[str, str],
    candidate: cabc.Mapping[str, str | None],
    message: str = "GitHub draft differs from verified release",
) -> None:
    """Require exact identities, e.g. a missing wheel digest refuses recovery.

    Raises
    ------
    ReleaseAssetError
        If empty or any expected digest is different or absent.
    """
    if not expected or any(
        candidate.get(name) != digest for name, digest in expected.items()
    ):
        raise ReleaseAssetError(message)
