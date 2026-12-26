"""Reconcile immutable release files with the provenance of each run."""

from __future__ import annotations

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


def _select_bytes(
    tag: str, path: Path, index: dict[str, PypiFile], assets: dict[str, str | None]
) -> None:
    """Prefer PyPI, then GitHub, then the current run's attested build.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    name = path.name
    if name in index:
        if name in assets and assets[name] != index[name].sha256:
            msg = f"GitHub and PyPI disagree for {name}"
            raise ReleaseAssetError(msg)
        if sha256_file(path) != index[name].sha256:
            download_pypi_file(index[name], path)
    elif name in assets and sha256_file(path) != assets[name]:
        path.unlink()
        _download(tag, path, assets[name])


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

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    bundles = _bundles(tag, assets)
    current = bundles[0]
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
    if current.name in selected and current.name not in assets:
        require_success(
            run_command(["gh", "release", "upload", tag, str(current)]), "upload proof"
        )
    for path in files:
        if path.name not in assets:
            require_success(
                run_command(["gh", "release", "upload", tag, str(path)]),
                "upload distribution",
            )
    return selected


def require_bundles(selected: dict[str, str], assets: dict[str, str | None]) -> None:
    """Refuse a missing or changed proof on final readback.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    if not selected or any(
        assets.get(name) != digest for name, digest in selected.items()
    ):
        msg = "verified provenance missing or changed on GitHub"
        raise ReleaseAssetError(msg)
