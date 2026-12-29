"""Exercise recovery ordering with an adapter that never accesses the host."""

from unittest import mock

import pytest

from scripts.release_assets import PypiFile, ReleaseAssetError
from scripts.release_ports import (
    ArtefactStoreOperations,
    GitHubReleaseOperations,
    ProvenancePolicy,
    ProvenanceVerificationOperations,
    PypiRestorationOperations,
    RecoveryPorts,
)
from scripts.release_recovery import (
    download_prior_bundles,
    execute_recovery,
    plan_recovery,
)


def _memory_release(
    evidence: list[str] | None = None,
) -> tuple[RecoveryPorts, mock.Mock]:
    """Supply one current proof and refuse unexpected filesystem operations.

    Returns
    -------
    tuple[RecoveryPorts, mock.Mock]
        A release port whose upload calls retain their order.
    """
    github = mock.create_autospec(GitHubReleaseOperations, instance=True, spec_set=True)
    store = mock.create_autospec(ArtefactStoreOperations, instance=True, spec_set=True)
    pypi = mock.create_autospec(PypiRestorationOperations, instance=True, spec_set=True)
    verifier = mock.create_autospec(
        ProvenanceVerificationOperations, instance=True, spec_set=True
    )
    store.bundles.return_value = (
        evidence if evidence is not None else ["10-1.sigstore.json"]
    )
    verifier.verify.return_value = True
    store.digest.return_value = "a" * 64
    github.download.side_effect = AssertionError("unexpected download")
    store.remove.side_effect = AssertionError("unexpected replacement")
    pypi.restore_pypi.side_effect = AssertionError("unexpected PyPI download")
    return RecoveryPorts(github, pypi, store, verifier), github


@pytest.mark.parametrize("existing", [False, True])
def test_recovery_uploads_only_missing_files(existing: bool) -> None:
    """First publication sends proof first and a partial retry preserves its wheel."""
    wheel = "absent.whl"
    assets: dict[str, str | None] = {wheel: "a" * 64} if existing else {}
    plan = plan_recovery("v1", (wheel,), {}, assets)
    adapter, github = _memory_release()
    selected = execute_recovery(
        plan,
        ProvenancePolicy(
            "owner/repo", "refs/tags/v1", "f" * 40, "workflow", "predicate"
        ),
        adapter=adapter,
    )
    assert selected == {"10-1.sigstore.json": "a" * 64}, (
        "only the selected proof is recorded"
    )
    assert [call.args[1] for call in github.upload.call_args_list] == [
        "10-1.sigstore.json",
        *([] if existing else [wheel]),
    ], "upload the proof and only missing distributions"


def test_conflicting_inventories_refuse_before_any_upload() -> None:
    """Policy rejects inconsistent remote identities before invoking a writer."""
    wheel = "absent.whl"
    plan = plan_recovery(
        "v1",
        (wheel,),
        {wheel: PypiFile("a" * 64, "https://example.org/wheel")},
        {wheel: "b" * 64},
    )
    adapter, github = _memory_release()
    with pytest.raises(ReleaseAssetError, match="disagree"):
        execute_recovery(
            plan,
            ProvenancePolicy(
                "owner/repo", "refs/tags/v1", "f" * 40, "workflow", "predicate"
            ),
            adapter=adapter,
        )
    github.upload.assert_not_called()


def test_prior_evidence_selection_preserves_the_store_inventory() -> None:
    """Adding a recovered proof cannot mutate a store-owned evidence list."""
    evidence = ["10-1.sigstore.json"]
    adapter, github = _memory_release(evidence)
    github.download.side_effect = None
    recovered = download_prior_bundles(
        "v3", {"9-1.sigstore.json": "a" * 64}, adapter=adapter
    )
    assert recovered == ["10-1.sigstore.json", "9-1.sigstore.json"], (
        "selection includes this attempt and the recovered proof"
    )
    assert evidence == ["10-1.sigstore.json"], "store inventory remains unchanged"
