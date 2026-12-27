"""Compare candidate release digests with PyPI's canonical inventory.

`digest_mismatches` compares named digest mappings. The two `require_*`
functions reject local files or GitHub assets that differ from that inventory.
They use `release_assets.PypiFile`, `ReleaseAssetError`, and `sha256_file`;
`release_assets_cli` uses the checks before upload and final publication.
"""

import typing as typ

from scripts.release_assets import PypiFile, ReleaseAssetError, sha256_file

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path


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
    distributions: cabc.Sequence[Path], index: cabc.Mapping[str, PypiFile]
) -> None:
    """Require local distributions to match the digests advertised by PyPI.

    Parameters
    ----------
    distributions : collections.abc.Sequence[pathlib.Path]
        The local wheel and source archive that would be released.
    index : collections.abc.Mapping[str, PypiFile]
        PyPI Simple-index entries for those distribution filenames.

    Raises
    ------
    ReleaseAssetError
        If any local distribution is absent from PyPI or has different bytes.
    """
    names = [path.name for path in distributions]
    local_digests = {path.name: sha256_file(path) for path in distributions}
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
    """
    problems = digest_mismatches(names, index, assets)
    if problems:
        msg = "; ".join(problems)
        raise ReleaseAssetError(msg)
    if bundle_name not in assets:
        msg = f"the GitHub Release is missing {bundle_name}"
        raise ReleaseAssetError(msg)
