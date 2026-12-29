"""Plan and execute recovery of immutable release bytes and provenance.

`plan_recovery` snapshots the PyPI and GitHub inventories, local files, and
source choices without external effects. `execute_recovery` uses the
four injected purpose-shaped ports to download, verify and upload as required.
`release_assets_cli` supplies that identity and invokes the plan and executor
while reconciling the draft.
"""

import dataclasses as dc
import enum
import re
import typing as typ

from scripts.release_assets import ReleaseAssetError
from scripts.release_digests import require_matching_digests

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from scripts.release_assets import PypiFile
    from scripts.release_ports import ProvenancePolicy, RecoveryPorts


class ByteSource(enum.StrEnum):
    """Canonical source decision, e.g. ByteSource.PYPI renders as "PyPI"."""

    PYPI = "PyPI"
    GITHUB = "GitHub"
    LOCAL = "local"


@dc.dataclass(frozen=True, slots=True)
class RecoveryPlan:
    """Snapshot inventory decisions made before any recovery writes.

    Dictionaries are copied at construction by plan_recovery. The frozen
    record prevents rebinding, while its copied mappings remain mutable.

    Examples
    --------
    >>> plan = RecoveryPlan("v1.0.0", (), {}, {}, {})
    >>> plan.tag
    'v1.0.0'
    """

    tag: str
    files: tuple[str, ...]
    index: dict[str, PypiFile]
    assets: dict[str, str | None]
    sources: dict[str, ByteSource]


def plan_recovery(
    tag: str,
    files: tuple[str, ...],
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
    >>> path = "buildlimits-1.0.0.tar.gz"
    >>> plan_recovery("v1.0.0", (path,), {}, {}).sources[path].value
    'local'
    """
    sources = {
        path: ByteSource.PYPI
        if path in index
        else ByteSource.GITHUB
        if path in assets
        else ByteSource.LOCAL
        for path in files
    }
    return RecoveryPlan(tag, files, dict(index), dict(assets), sources)


def _download(
    tag: str,
    path: str,
    expected: str | None,
    *,
    adapter: RecoveryPorts,
) -> None:
    """Require the advertised digest when recovering any GitHub file.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    if not expected:
        msg = f"missing GitHub digest for {path}"
        raise ReleaseAssetError(msg)
    adapter.github.download(tag, path)
    if adapter.store.digest(path) != expected:
        msg = f"downloaded GitHub bytes differ for {path}"
        raise ReleaseAssetError(msg)


def _restore_pypi_bytes(
    path: str,
    index: dict[str, PypiFile],
    assets: dict[str, str | None],
    *,
    adapter: RecoveryPorts,
) -> None:
    """Restore the PyPI copy after rejecting any conflicting GitHub digest.

    For example, a local build that differs from the PyPI wheel is replaced
    with the verified PyPI bytes when GitHub has no conflicting copy.

    Raises
    ------
    ReleaseAssetError
        If GitHub and PyPI advertise different bytes for the same file.
    """
    name = path
    if name in assets and assets[name] != index[name].sha256:
        msg = f"GitHub and PyPI disagree for {name}"
        raise ReleaseAssetError(msg)
    if adapter.store.digest(path) != index[name].sha256:
        adapter.pypi.restore_pypi(index[name], path)


def _replace_github_bytes(
    tag: str, path: str, expected: str | None, *, adapter: RecoveryPorts
) -> None:
    """Restore a previously published GitHub file after checking its digest.

    For example, a differing local archive is replaced only after the release
    download matches the advertised SHA-256 digest.
    """
    if adapter.store.digest(path) != expected:
        adapter.store.remove(path)
        _download(tag, path, expected, adapter=adapter)


def fetch_or_reuse_distribution(
    plan: RecoveryPlan, path: str, adapter: RecoveryPorts
) -> None:
    """Prefer PyPI, then GitHub, then this run's attested build.

    Examples
    --------
    >>> plan = RecoveryPlan("v1.0.0", ("build.whl",), {}, {},
    ...                     {"build.whl": ByteSource.LOCAL})
    >>> from unittest.mock import Mock
    >>> adapter = Mock()
    >>> fetch_or_reuse_distribution(plan, plan.files[0], adapter)
    >>> adapter.mock_calls
    []
    """
    tag, index, assets = plan.tag, plan.index, plan.assets
    name = path
    source = plan.sources[name]
    match source:
        case ByteSource.PYPI:
            _restore_pypi_bytes(path, index, assets, adapter=adapter)
        case ByteSource.GITHUB:
            _replace_github_bytes(tag, path, assets[name], adapter=adapter)


def download_prior_bundles(
    tag: str,
    assets: dict[str, str | None],
    *,
    adapter: RecoveryPorts,
) -> list[str]:
    """Recover previously published evidence alongside the new bundle.

    Returns
    -------
    list[str]

    Raises
    ------
    ReleaseAssetError
        If this attempt produced an unexpected number of bundles.

    Examples
    --------
    >>> from unittest.mock import Mock
    >>> adapter = Mock()
    >>> adapter.store.bundles.return_value = ["1-1.sigstore.json"]
    >>> proofs = download_prior_bundles(
    ...     "v1.0.0", {}, adapter=adapter
    ... )
    >>> proofs
    ['1-1.sigstore.json']
    """
    bundles = list(adapter.store.bundles())
    if len(bundles) != 1:
        msg = "expected exactly one build provenance bundle"
        raise ReleaseAssetError(msg)
    current = bundles[0]
    for name, digest in assets.items():
        if PROVENANCE_NAME_PATTERN.fullmatch(name) and name != current:
            previous = name
            _download(tag, previous, digest, adapter=adapter)
            bundles.append(previous)
    return bundles


def _select_provenance(
    plan: RecoveryPlan,
    identity: ProvenancePolicy,
    adapter: RecoveryPorts,
) -> tuple[str, dict[str, str]]:
    """Select verified bundles for canonical files and identify this run's.

    For example, a previously published wheel may select an older bundle while
    a new source archive selects this attempt's bundle; return the current
    bundle and the selected bundle digests.

    Returns
    -------
    tuple[str, dict[str, str]]
        The current bundle and verified bundle digests for the distributions.

    """
    tag, files, assets = plan.tag, plan.files, plan.assets
    bundles = download_prior_bundles(tag, assets, adapter=adapter)
    selected: dict[str, str] = {}
    for path in files:
        fetch_or_reuse_distribution(plan, path, adapter)
        proof = _matching_proof(path, bundles, identity, adapter)
        selected[proof] = adapter.store.digest(proof)
    return bundles[0], selected


def _matching_proof(
    path: str,
    bundles: list[str],
    identity: ProvenancePolicy,
    adapter: RecoveryPorts,
) -> str:
    """Find one successfully verified exact subject across independent bundles.

    A bundle rejected for this distribution may still cover a different file
    from an earlier attempt. Continue to other candidates, but require one
    complete successful verification before selecting any proof.

    Returns
    -------
    str
        The bundle whose verified subject matches the canonical file bytes.

    Raises
    ------
    ReleaseAssetError
        If no candidate supplies a successfully verified matching subject.
    """
    failures = 0
    for bundle in reversed(bundles):
        try:
            if adapter.verifier.verify(path, bundle, identity):
                return bundle
        except ReleaseAssetError:
            failures += 1
    message = (
        f"no matching verified provenance for {path}; "
        f"{failures} verifier failure(s), {len(bundles)} candidate(s)"
    )
    raise ReleaseAssetError(message)


def _upload_missing_provenance(
    plan: RecoveryPlan,
    current: str,
    selected: dict[str, str],
    adapter: RecoveryPorts,
) -> None:
    """Upload this run's bundle when the release does not already contain it.

    For example, a verified current bundle is uploaded before any new
    distribution files when its filename is absent from the release inventory.
    """
    tag, assets = plan.tag, plan.assets
    if current in selected and current not in assets:
        adapter.github.upload(tag, current)


def _upload_missing_distributions(
    tag: str,
    files: tuple[str, ...],
    assets: dict[str, str | None],
    *,
    adapter: RecoveryPorts,
) -> None:
    """Upload only distribution files absent from the immutable release.

    For example, a wheel already present by name is left intact while a missing
    source archive is uploaded.
    """
    for path in files:
        if path not in assets:
            adapter.github.upload(tag, path)


def execute_recovery(
    plan: RecoveryPlan,
    identity: ProvenancePolicy,
    *,
    adapter: RecoveryPorts,
) -> dict[str, str]:
    """Fetch canonical bytes, verify them and upload missing artefacts.

    Returns
    -------
    dict[str, str]
        Digests of the selected provenance bundles.

    Examples
    --------
    >>> from unittest.mock import Mock
    >>> from scripts.release_ports import ProvenancePolicy
    >>> adapter = Mock()
    >>> adapter.store.bundles.return_value = ["1-1.sigstore.json"]
    >>> adapter.verifier.verify.return_value = True
    >>> adapter.store.digest.return_value = "abc"
    >>> plan = RecoveryPlan("v1", ("a.whl",), {}, {}, {"a.whl": ByteSource.LOCAL})
    >>> identity = Mock(spec=ProvenancePolicy)
    >>> execute_recovery(plan, identity, adapter=adapter)
    {'1-1.sigstore.json': 'abc'}
    """
    tag, files, assets = plan.tag, plan.files, plan.assets
    current, selected = _select_provenance(plan, identity, adapter)
    _upload_missing_provenance(plan, current, selected, adapter)
    _upload_missing_distributions(tag, files, assets, adapter=adapter)
    return selected


def require_bundles(selected: dict[str, str], assets: dict[str, str | None]) -> None:
    """Refuse a missing or changed proof on final readback.

    Examples
    --------
    >>> require_bundles({"123-456.sigstore.json": "abc"},
    ...                 {"123-456.sigstore.json": "abc"})
    """
    require_matching_digests(
        selected, assets, "verified provenance missing or changed on GitHub"
    )


PROVENANCE_NAME_PATTERN = re.compile(r"[0-9]+-[0-9]+\.sigstore\.json")


def require_draft_assets(
    assets: dict[str, str | None], expected: cabc.Collection[str], *, is_draft: bool
) -> dict[str, str | None]:
    """Accept draft files and evidence, e.g. an extra wheel is refused.

    Returns
    -------
    dict[str, str | None]
        Validated inventory.

    Raises
    ------
    ReleaseAssetError
        If public or carrying assets outside the release contract.
    """
    if not is_draft:
        msg = "release must be a draft before reconciliation"
        raise ReleaseAssetError(msg)
    if any(
        not PROVENANCE_NAME_PATTERN.fullmatch(name)
        for name in assets.keys() - set(expected)
    ):
        msg = "unexpected asset on GitHub release"
        raise ReleaseAssetError(msg)
    return assets
