"""Exercise release guards that stop unsafe inventory and staging changes.

These tests exercise release helper failures independently of the workflow
so a rejected candidate cannot advance to publication.
"""

from pathlib import Path

import pytest

from scripts import release_assets_cli, release_recovery
from scripts.release_assets import ReleaseAssetError
from scripts.release_commands import Result


def test_prior_bundle_recovery_rejects_ambiguous_current_bundles(
    tmp_path: Path,
) -> None:
    """Recovery needs exactly one bundle produced by the current attempt."""
    (tmp_path / "10-1.sigstore.json").write_text("{}", encoding="utf-8")
    (tmp_path / "10-2.sigstore.json").write_text("{}", encoding="utf-8")

    with pytest.raises(ReleaseAssetError, match="exactly one"):
        release_recovery.download_prior_bundles("v1.0.0", {}, directory=tmp_path)


def test_attestation_verifier_failure_is_a_release_refusal(tmp_path: Path) -> None:
    """A failed GitHub verifier must not be interpreted as missing evidence."""
    distribution = tmp_path / "buildlimits-1.0.0-py3-none-any.whl"
    bundle = tmp_path / "10-1.sigstore.json"
    distribution.write_bytes(b"wheel")
    bundle.write_text("{}", encoding="utf-8")

    def reject(_arguments: list[str]) -> Result:
        """Model a verifier that ran and rejected its input."""
        return Result(1, "", "signature verification failed")

    with pytest.raises(ReleaseAssetError, match="gh attestation verify failed"):
        release_recovery.verify_distribution(
            distribution,
            bundle,
            identity=release_recovery.ReleaseIdentity(
                "leynos/buildlimits", "refs/tags/v1.0.0", "f" * 40
            ),
            runner=reject,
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
