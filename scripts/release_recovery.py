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

from scripts.release_assets import ReleaseAssetError

if typ.TYPE_CHECKING:
    from pathlib import Path

    from scripts.release_assets import PypiFile
    from scripts.release_ports import ProvenancePolicy, ReleaseOperations


@dc.dataclass(frozen=True, slots=True)
class RecoveryPlan:
    """Immutable inventory decisions made before any recovery writes.

    Examples
    --------
    >>> plan = RecoveryPlan("v1.0.0", (), {}, {}, {})
    >>> plan.tag
    'v1.0.0'
    """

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
    >>> from pathlib import Path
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


def _download(
    tag: str,
    path: Path,
    expected: str | None,
    *,
    adapter: ReleaseOperations,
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
    adapter.download(tag, path)
    if adapter.digest(path) != expected:
        msg = f"downloaded GitHub bytes differ for {path.name}"
        raise ReleaseAssetError(msg)


def _restore_pypi_bytes(
    path: Path,
    index: dict[str, PypiFile],
    assets: dict[str, str | None],
    *,
    adapter: ReleaseOperations,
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
    if adapter.digest(path) != index[name].sha256:
        adapter.restore_pypi(index[name], path)


def _replace_github_bytes(
    tag: str, path: Path, expected: str | None, *, adapter: ReleaseOperations
) -> None:
    """Restore a previously published GitHub file after checking its digest.

    For example, a differing local archive is replaced only after the release
    download matches the advertised SHA-256 digest.
    """
    if adapter.digest(path) != expected:
        adapter.remove(path)
        _download(tag, path, expected, adapter=adapter)


def fetch_or_reuse_distribution(
    plan: RecoveryPlan, path: Path, adapter: ReleaseOperations
) -> None:
    """Prefer PyPI, then GitHub, then this run's attested build.

    Examples
    --------
    >>> from pathlib import Path
    >>> plan = RecoveryPlan("v1.0.0", (Path("build.whl"),), {}, {},
    ...                     {"build.whl": "local"})
    >>> from unittest.mock import Mock
    >>> adapter = Mock()
    >>> fetch_or_reuse_distribution(plan, plan.files[0], adapter)
    >>> adapter.mock_calls
    []
    """
    tag, index, assets = plan.tag, plan.index, plan.assets
    name = path.name
    source = plan.sources[name]
    match source:
        case "PyPI":
            _restore_pypi_bytes(path, index, assets, adapter=adapter)
        case "GitHub":
            _replace_github_bytes(tag, path, assets[name], adapter=adapter)


def download_prior_bundles(
    tag: str,
    assets: dict[str, str | None],
    *,
    directory: Path,
    adapter: ReleaseOperations,
) -> list[Path]:
    """Recover previously published evidence alongside the new bundle.

    Returns
    -------
    list[Path]

    Raises
    ------
    ReleaseAssetError
        If this attempt produced an unexpected number of bundles.

    Examples
    --------
    >>> from pathlib import Path
    >>> directory = Path("dist")
    >>> from unittest.mock import Mock
    >>> adapter = Mock()
    >>> adapter.bundles.return_value = [directory / "1-1.sigstore.json"]
    >>> proofs = download_prior_bundles(
    ...     "v1.0.0", {}, directory=directory, adapter=adapter
    ... )
    >>> [path.name for path in proofs]
    ['1-1.sigstore.json']
    """
    bundles = adapter.bundles(directory)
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
            _download(tag, previous, digest, adapter=adapter)
            bundles.append(previous)
    return bundles


def _select_provenance(
    plan: RecoveryPlan,
    identity: ProvenancePolicy,
    adapter: ReleaseOperations,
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
    bundles = download_prior_bundles(tag, assets, directory=directory, adapter=adapter)
    selected: dict[str, str] = {}
    for path in files:
        fetch_or_reuse_distribution(plan, path, adapter)
        proof = _matching_proof(path, bundles, identity, adapter)
        selected[proof.name] = adapter.digest(proof)
    return bundles[0], selected


def _matching_proof(
    path: Path,
    bundles: list[Path],
    identity: ProvenancePolicy,
    adapter: ReleaseOperations,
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
            if adapter.verify(path, bundle, identity):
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
    adapter: ReleaseOperations,
) -> None:
    """Upload this run's bundle when the release does not already contain it.

    For example, a verified current bundle is uploaded before any new
    distribution files when its filename is absent from the release inventory.
    """
    tag, assets = plan.tag, plan.assets
    if current.name in selected and current.name not in assets:
        adapter.upload(tag, current)


def _upload_missing_distributions(
    tag: str,
    files: tuple[Path, ...],
    assets: dict[str, str | None],
    *,
    adapter: ReleaseOperations,
) -> None:
    """Upload only distribution files absent from the immutable release.

    For example, a wheel already present by name is left intact while a missing
    source archive is uploaded.
    """
    for path in files:
        if path.name not in assets:
            adapter.upload(tag, path)


def execute_recovery(
    plan: RecoveryPlan,
    identity: ProvenancePolicy,
    *,
    adapter: ReleaseOperations,
    directory: Path,
) -> dict[str, str]:
    """Fetch canonical bytes, verify them and upload missing artefacts.

    Returns
    -------
    dict[str, str]
        Digests of the selected provenance bundles.

    Examples
    --------
    >>> from pathlib import Path
    >>> from unittest.mock import Mock
    >>> from scripts.release_ports import ProvenancePolicy
    >>> adapter = Mock()
    >>> adapter.bundles.return_value = [Path("1-1.sigstore.json")]
    >>> adapter.verify.return_value = True
    >>> adapter.digest.return_value = "abc"
    >>> plan = RecoveryPlan("v1", (Path("a.whl"),), {}, {}, {"a.whl": "local"})
    >>> identity = Mock(spec=ProvenancePolicy)
    >>> execute_recovery(plan, identity, adapter=adapter, directory=Path("."))
    {'1-1.sigstore.json': 'abc'}
    """
    tag, files, assets = plan.tag, plan.files, plan.assets
    current, selected = _select_provenance(plan, identity, adapter, directory)
    _upload_missing_provenance(plan, current, selected, adapter)
    _upload_missing_distributions(tag, files, assets, adapter=adapter)
    return selected


def require_bundles(selected: dict[str, str], assets: dict[str, str | None]) -> None:
    """Refuse a missing or changed proof on final readback.

    Raises
    ------
    ReleaseAssetError
        If the selected provenance is absent from GitHub or has changed.

    Examples
    --------
    >>> require_bundles({"123-456.sigstore.json": "abc"},
    ...                 {"123-456.sigstore.json": "abc"})
    """
    if not selected or any(
        assets.get(name) != digest for name, digest in selected.items()
    ):
        msg = "verified provenance missing or changed on GitHub"
        raise ReleaseAssetError(msg)
