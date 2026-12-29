"""Exercise release guards that stop unsafe inventory and staging changes.

These tests exercise release helper failures independently of the workflow
so a rejected candidate cannot advance to publication.
"""

from pathlib import Path
from unittest import mock

import pytest

from scripts import release_assets_cli, release_recovery
from scripts.release_assets import ReleaseAssetError
from scripts.release_commands import Result
from scripts.release_composition import recovery_ports
from scripts.release_ports import ProvenancePolicy
from scripts.release_store import ArtefactStore
from scripts.release_verifier import ProvenanceVerifier


def test_prior_bundle_recovery_rejects_ambiguous_current_bundles(
    tmp_path: Path,
) -> None:
    """Recovery needs exactly one bundle produced by the current attempt."""
    (tmp_path / "10-1.sigstore.json").write_text("{}", encoding="utf-8")
    (tmp_path / "10-2.sigstore.json").write_text("{}", encoding="utf-8")

    with pytest.raises(ReleaseAssetError, match="exactly one"):
        release_recovery.download_prior_bundles(
            "v1.0.0",
            {},
            adapter=recovery_ports(
                lambda _: Result(0, "", ""), ArtefactStore(evidence_directory=tmp_path)
            ),
        )


def test_attestation_verifier_failure_is_a_release_refusal(tmp_path: Path) -> None:
    """A failed GitHub verifier must not be interpreted as missing evidence."""
    distribution = tmp_path / "buildlimits-1.0.0-py3-none-any.whl"
    bundle = tmp_path / "10-1.sigstore.json"
    distribution.write_bytes(b"wheel")
    bundle.write_text("{}", encoding="utf-8")

    reject = mock.Mock(return_value=Result(1, "", "signature verification failed"))

    with pytest.raises(ReleaseAssetError, match="gh attestation verify failed"):
        ProvenanceVerifier(reject, ArtefactStore(tmp_path, tmp_path)).verify(
            distribution.name,
            bundle.name,
            identity=ProvenancePolicy(
                "leynos/buildlimits",
                "refs/tags/v1.0.0",
                "f" * 40,
                "leynos/buildlimits/.github/workflows/release.yml",
                "https://slsa.dev/provenance/v1",
            ),
        )


def test_staging_cleanup_refuses_nested_entries(tmp_path: Path) -> None:
    """Never unlink a nested staging tree while cleaning stale files."""
    nested = tmp_path / "old-run"
    nested.mkdir()
    marker = nested / "keep.txt"
    marker.write_text("owned by prior state", encoding="utf-8")

    with pytest.raises(ReleaseAssetError, match="nested entry"):
        release_assets_cli._clear_directory(tmp_path)

    assert marker.read_text(encoding="utf-8") == "owned by prior state", (
        "release guard preserves the expected state"
    )


def test_replacement_refuses_directory(tmp_path: Path) -> None:
    """A failed unlink names the candidate and preserves the original error."""
    with pytest.raises(ReleaseAssetError, match="Cannot remove local") as raised:
        ArtefactStore(distribution_directory=tmp_path.parent).remove(tmp_path.name)
    assert isinstance(raised.value.__cause__, IsADirectoryError), (
        "the filesystem refusal remains available to the operator"
    )
