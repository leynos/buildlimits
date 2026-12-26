"""Reconcile immutable release files with the provenance of each run."""

import json
import os
import re
import typing as typ
from pathlib import Path

from scripts.release_assets import ReleaseAssetError, sha256_file
from scripts.release_commands import download_pypi_file, require_success, run_command
from scripts.release_provenance import has_matching_subject

if typ.TYPE_CHECKING:
    from scripts.release_assets import PypiFile


def _verified(path: Path, bundle: Path) -> bool:
    """Check signer, source commit, tag and exact file subject together.

    Returns
    -------
    bool
    """
    repo = os.environ["GITHUB_REPOSITORY"]
    result = run_command([
        "gh",
        "attestation",
        "verify",
        str(path),
        "--bundle",
        str(bundle),
        "--repo",
        repo,
        "--signer-workflow",
        f"{repo}/.github/workflows/release.yml",
        "--source-ref",
        os.environ["GITHUB_REF"],
        "--source-digest",
        os.environ["GITHUB_SHA"],
        "--predicate-type",
        "https://slsa.dev/provenance/v1",
        "--deny-self-hosted-runners",
        "--format",
        "json",
    ])
    return result.returncode == 0 and has_matching_subject(
        json.loads(result.stdout), path.name, sha256_file(path)
    )


def _download(tag: str, path: Path, expected: str | None) -> None:
    """Require the advertised digest when recovering any GitHub file.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    if not expected:
        msg = f"missing GitHub digest for {path.name}"
        raise ReleaseAssetError(msg)
    result = run_command([
        "gh",
        "release",
        "download",
        tag,
        "--pattern",
        path.name,
        "--output",
        str(path),
    ])
    require_success(result, "gh release download")
    if sha256_file(path) != expected:
        msg = f"downloaded GitHub bytes differ for {path.name}"
        raise ReleaseAssetError(msg)


def _select_pypi_bytes(
    path: Path, index: dict[str, PypiFile], assets: dict[str, str | None]
) -> None:
    """Restore the PyPI copy after rejecting any conflicting GitHub digest.

    For example, a local build that differs from the PyPI wheel is replaced
    with the verified PyPI bytes when GitHub has no conflicting copy.

    Raises
    ------
    ReleaseAssetError
        If GitHub and PyPI advertise different bytes for the same file.
    """
    name = path.name
    if name in assets and assets[name] != index[name].sha256:
        msg = f"GitHub and PyPI disagree for {name}"
        raise ReleaseAssetError(msg)
    if sha256_file(path) != index[name].sha256:
        download_pypi_file(index[name], path)


def _select_github_bytes(tag: str, path: Path, expected: str | None) -> None:
    """Restore a previously published GitHub file after checking its digest.

    For example, a differing local archive is replaced only after the release
    download matches the advertised SHA-256 digest.
    """
    if sha256_file(path) != expected:
        path.unlink()
        _download(tag, path, expected)


def _select_bytes(
    tag: str, path: Path, index: dict[str, PypiFile], assets: dict[str, str | None]
) -> None:
    """Prefer PyPI, then GitHub, then this run's attested build."""
    name = path.name
    if name in index:
        _select_pypi_bytes(path, index, assets)
    elif name in assets:
        _select_github_bytes(tag, path, assets[name])


def _bundles(tag: str, assets: dict[str, str | None]) -> list[Path]:
    """Recover previously published evidence alongside the new bundle.

    Returns
    -------
    list[Path]

    Raises
    ------
    ReleaseAssetError
        If this attempt produced an unexpected number of bundles.
    """
    directory = Path("dist/attestations")
    bundles = list(directory.glob("*.sigstore.json"))
    if len(bundles) != 1:
        msg = "expected exactly one build provenance bundle"
        raise ReleaseAssetError(msg)
    current = bundles[0]
    for name, digest in assets.items():
        if (
            re.fullmatch(r"[0-9]+-[0-9]+\.sigstore\.json", name)
            and name != current.name
        ):
            previous = directory / name
            _download(tag, previous, digest)
            bundles.append(previous)
    return bundles


def _select_provenance(
    tag: str,
    files: tuple[Path, ...],
    index: dict[str, PypiFile],
    assets: dict[str, str | None],
) -> tuple[Path, dict[str, str]]:
    """Select verified bundles for canonical files and identify this run's.

    For example, a previously published wheel may select an older bundle while
    a new source archive selects this attempt's bundle; return the current
    bundle and the selected bundle digests.

    Returns
    -------
    tuple[Path, dict[str, str]]
        The current bundle and verified bundle digests for the distributions.

    Raises
    ------
    ReleaseAssetError
        If a distribution has no verified provenance.
    """
    bundles = _bundles(tag, assets)
    selected: dict[str, str] = {}
    for path in files:
        _select_bytes(tag, path, index, assets)
        proof = next(
            (bundle for bundle in reversed(bundles) if _verified(path, bundle)), None
        )
        if proof is None:
            msg = f"no matching verified provenance for {path.name}"
            raise ReleaseAssetError(msg)
        selected[proof.name] = sha256_file(proof)
    return bundles[0], selected


def _upload_missing_provenance(
    tag: str, current: Path, selected: dict[str, str], assets: dict[str, str | None]
) -> None:
    """Upload this run's bundle when the release does not already contain it.

    For example, a verified current bundle is uploaded before any new
    distribution files when its filename is absent from the release inventory.
    """
    if current.name in selected and current.name not in assets:
        require_success(
            run_command(["gh", "release", "upload", tag, str(current)]), "upload proof"
        )


def _upload_missing_distributions(
    tag: str, files: tuple[Path, ...], assets: dict[str, str | None]
) -> None:
    """Upload only distribution files absent from the immutable release.

    For example, a wheel already present by name is left intact while a missing
    source archive is uploaded.
    """
    for path in files:
        if path.name not in assets:
            require_success(
                run_command(["gh", "release", "upload", tag, str(path)]),
                "upload distribution",
            )


def prepare(
    tag: str,
    files: tuple[Path, ...],
    index: dict[str, PypiFile],
    assets: dict[str, str | None],
) -> dict[str, str]:
    """Recover a canonical pair and upload evidence before distribution bytes.

    Returns
    -------
    dict[str, str]
    """
    current, selected = _select_provenance(tag, files, index, assets)
    _upload_missing_provenance(tag, current, selected, assets)
    _upload_missing_distributions(tag, files, assets)
    return selected


def require_bundles(selected: dict[str, str], assets: dict[str, str | None]) -> None:
    """Refuse a missing or changed proof on final readback.

    Raises
    ------
    ReleaseAssetError
        If the selected provenance is absent from GitHub or has changed.
    """
    if not selected or any(
        assets.get(name) != digest for name, digest in selected.items()
    ):
        msg = "verified provenance missing or changed on GitHub"
        raise ReleaseAssetError(msg)
