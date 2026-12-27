"""Plan and execute recovery of immutable release bytes and provenance.

`plan_recovery` snapshots the PyPI and GitHub inventories, local files, and
source choices without external effects. `execute_recovery` uses
`release_commands` to download or upload only when needed and
`release_provenance` to verify exact file subjects against workflow identity.
`release_assets_cli` supplies that identity and invokes the plan and executor
while reconciling the draft.
"""

import dataclasses as dc
import json
import re
import typing as typ
from pathlib import Path

from scripts.release_assets import ReleaseAssetError, sha256_file
from scripts.release_commands import download_pypi_file, require_success, run_command
from scripts.release_provenance import has_matching_subject

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from scripts.release_assets import PypiFile
    from scripts.release_commands import Result


@dc.dataclass(frozen=True, slots=True)
class ReleaseIdentity:
    """Workflow identity required when verifying a distribution's provenance."""

    repository: str
    ref: str
    sha: str


@dc.dataclass(frozen=True, slots=True)
class RecoveryPlan:
    """Immutable inventory decisions made before any recovery writes."""

    tag: str
    files: tuple[Path, ...]
    index: dict[str, PypiFile]
    assets: dict[str, str | None]
    sources: dict[str, str]


def plan_recovery(
    tag: str,
    files: tuple[Path, ...],
    index: dict[str, PypiFile],
    assets: dict[str, str | None],
) -> RecoveryPlan:
    """Snapshot supplied inventories without invoking clients or changing files.

    Returns
    -------
    RecoveryPlan
        Explicit inputs to the recovery executor.

    Examples
    --------
    >>> path = Path("buildlimits-1.0.0.tar.gz")
    >>> plan_recovery("v1.0.0", (path,), {}, {}).sources[path.name]
    'local'
    """
    sources = {
        path.name: "PyPI"
        if path.name in index
        else "GitHub"
        if path.name in assets
        else "local"
        for path in files
    }
    return RecoveryPlan(tag, files, dict(index), dict(assets), sources)


def verify_distribution(
    path: Path,
    bundle: Path,
    *,
    identity: ReleaseIdentity,
    runner: cabc.Callable[[list[str]], Result],
) -> bool:
    """Check signer, source commit, tag and exact file subject together.

    Returns
    -------
    bool
    """
    repo = identity.repository
    result = runner([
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
        identity.ref,
        "--source-digest",
        identity.sha,
        "--predicate-type",
        "https://slsa.dev/provenance/v1",
        "--deny-self-hosted-runners",
        "--format",
        "json",
    ])
    require_success(result, "gh attestation verify")
    return has_matching_subject(json.loads(result.stdout), path.name, sha256_file(path))


def _download(
    tag: str,
    path: Path,
    expected: str | None,
    *,
    runner: cabc.Callable[[list[str]], Result] | None = None,
) -> None:
    """Require the advertised digest when recovering any GitHub file.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    if not expected:
        msg = f"missing GitHub digest for {path.name}"
        raise ReleaseAssetError(msg)
    runner = run_command if runner is None else runner
    result = runner([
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
    path: Path,
    index: dict[str, PypiFile],
    assets: dict[str, str | None],
    *,
    runner: cabc.Callable[..., Result],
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
        download_pypi_file(index[name], path, runner=runner)


def _select_github_bytes(
    tag: str, path: Path, expected: str | None, *, runner: cabc.Callable[..., Result]
) -> None:
    """Restore a previously published GitHub file after checking its digest.

    For example, a differing local archive is replaced only after the release
    download matches the advertised SHA-256 digest.
    """
    if sha256_file(path) != expected:
        path.unlink()
        _download(tag, path, expected, runner=runner)


def fetch_or_reuse_distribution(
    plan: RecoveryPlan, path: Path, runner: cabc.Callable[..., Result]
) -> None:
    """Prefer PyPI, then GitHub, then this run's attested build."""
    tag, index, assets = plan.tag, plan.index, plan.assets
    name = path.name
    source = plan.sources[name]
    print(f"release distribution={name} source={source}")
    match source:
        case "PyPI":
            _select_pypi_bytes(path, index, assets, runner=runner)
        case "GitHub":
            _select_github_bytes(tag, path, assets[name], runner=runner)


def download_prior_bundles(
    tag: str,
    assets: dict[str, str | None],
    *,
    directory: Path = Path("dist/attestations"),
    runner: cabc.Callable[..., Result] | None = None,
) -> list[Path]:
    """Recover previously published evidence alongside the new bundle.

    Returns
    -------
    list[Path]

    Raises
    ------
    ReleaseAssetError
        If this attempt produced an unexpected number of bundles.
    """
    runner = run_command if runner is None else runner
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
            _download(tag, previous, digest, runner=runner)
            bundles.append(previous)
    return bundles


def _select_provenance(
    plan: RecoveryPlan,
    identity: ReleaseIdentity,
    runner: cabc.Callable[[list[str]], Result],
    directory: Path,
) -> tuple[Path, dict[str, str]]:
    """Select verified bundles for canonical files and identify this run's.

    For example, a previously published wheel may select an older bundle while
    a new source archive selects this attempt's bundle; return the current
    bundle and the selected bundle digests.

    Returns
    -------
    tuple[Path, dict[str, str]]
        The current bundle and verified bundle digests for the distributions.

    """
    tag, files, assets = plan.tag, plan.files, plan.assets
    bundles = download_prior_bundles(tag, assets, directory=directory, runner=runner)
    selected: dict[str, str] = {}
    for path in files:
        fetch_or_reuse_distribution(plan, path, runner)
        proof = _matching_proof(path, bundles, identity, runner)
        selected[proof.name] = sha256_file(proof)
    return bundles[0], selected


def _matching_proof(
    path: Path,
    bundles: list[Path],
    identity: ReleaseIdentity,
    runner: cabc.Callable[[list[str]], Result],
) -> Path:
    """Find one successfully verified exact subject across independent bundles.

    A bundle rejected for this distribution may still cover a different file
    from an earlier attempt. Continue to other candidates, but require one
    complete successful verification before selecting any proof.

    Returns
    -------
    Path
        The bundle whose verified subject matches the canonical file bytes.

    Raises
    ------
    ReleaseAssetError
        If no candidate supplies a successfully verified matching subject.
    """
    failures = 0
    for bundle in reversed(bundles):
        try:
            if verify_distribution(path, bundle, identity=identity, runner=runner):
                return bundle
        except ReleaseAssetError, json.JSONDecodeError:
            failures += 1
    message = (
        f"no matching verified provenance for {path.name}; "
        f"{failures} verifier failure(s), {len(bundles)} candidate(s)"
    )
    raise ReleaseAssetError(message)


def _upload_missing_provenance(
    plan: RecoveryPlan,
    current: Path,
    selected: dict[str, str],
    runner: cabc.Callable[..., Result],
) -> None:
    """Upload this run's bundle when the release does not already contain it.

    For example, a verified current bundle is uploaded before any new
    distribution files when its filename is absent from the release inventory.
    """
    tag, assets = plan.tag, plan.assets
    if current.name in selected and current.name not in assets:
        print(f"release upload={current.name}")
        require_success(
            runner(["gh", "release", "upload", tag, str(current)]), "upload proof"
        )


def _upload_missing_distributions(
    tag: str,
    files: tuple[Path, ...],
    assets: dict[str, str | None],
    *,
    runner: cabc.Callable[..., Result],
) -> None:
    """Upload only distribution files absent from the immutable release.

    For example, a wheel already present by name is left intact while a missing
    source archive is uploaded.
    """
    for path in files:
        if path.name not in assets:
            print(f"release upload={path.name}")
            require_success(
                runner(["gh", "release", "upload", tag, str(path)]),
                "upload distribution",
            )


def execute_recovery(
    plan: RecoveryPlan,
    identity: ReleaseIdentity,
    *,
    runner: cabc.Callable[[list[str]], Result] | None = None,
    directory: Path = Path("dist/attestations"),
) -> dict[str, str]:
    """Fetch canonical bytes, verify them and upload missing artefacts.

    Returns
    -------
    dict[str, str]
        Digests of the selected provenance bundles.
    """
    tag, files, assets = plan.tag, plan.files, plan.assets
    runner = run_command if runner is None else runner
    current, selected = _select_provenance(plan, identity, runner, directory)
    _upload_missing_provenance(plan, current, selected, runner)
    _upload_missing_distributions(tag, files, assets, runner=runner)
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
