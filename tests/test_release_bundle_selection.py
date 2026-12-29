"""Select an exact verified subject despite unrelated provenance candidates.

The release_recovery tests use local bundles to check that draft recovery
selects provenance for the requested distribution before uploading assets.
"""

import json
from pathlib import Path

import pytest

from scripts import release_recovery as recovery
from scripts.release_assets import ReleaseAssetError
from scripts.release_commands import Result
from scripts.release_files import sha256_file
from scripts.release_gateway import ReleaseAdapter
from scripts.release_ports import ProvenancePolicy


def _verification(wheel: Path, newer_exit: int, *, is_match: bool) -> Result:
    """Return a verifier rejection, an unrelated subject or a matching wheel.

    Returns
    -------
    Result
        The simulated command status and verified subject document.
    """
    if not is_match and newer_exit:
        return Result(1, "", "verification rejected")
    subject = {
        "name": wheel.name if is_match else "other.whl",
        "digest": {"sha256": sha256_file(wheel)},
    }
    document = [{"verificationResult": {"statement": {"subject": [subject]}}}]
    return Result(0, json.dumps(document), "")


@pytest.mark.parametrize("newer_exit", [0, 1])
@pytest.mark.parametrize("has_matching_proof", [True, False])
def test_unrelated_bundles_do_not_hide_an_older_verified_subject(
    tmp_path: Path, newer_exit: int, *, has_matching_proof: bool
) -> None:
    """Only a successful exact-subject verification can authorize selection."""
    wheel = tmp_path / "release.whl"
    wheel.write_bytes(b"release bytes")
    directory = tmp_path / "bundles"
    directory.mkdir()
    current = directory / "30-1.sigstore.json"
    current.write_bytes(b"current bundle")
    previous = {"10-1.sigstore.json": b"older", "20-1.sigstore.json": b"newer"}
    for name, data in previous.items():
        (tmp_path / name).write_bytes(data)
    assets: dict[str, str | None] = {
        name: sha256_file(tmp_path / name) for name in previous
    }
    plan = recovery.plan_recovery("v1", (wheel.name,), {}, assets)
    identity = ProvenancePolicy(
        "owner/repo",
        "refs/tags/v1",
        "a" * 40,
        "owner/repo/.github/workflows/release.yml",
        "https://slsa.dev/provenance/v1",
    )
    verified: list[str] = []

    def runner(arguments: list[str]) -> Result:
        """Model verifier outcomes independently of the selection policy."""
        if arguments[1:3] == ["release", "download"]:
            destination = Path(arguments[-1])
            destination.write_bytes(previous[destination.name])
            return Result(0, "", "")
        assert arguments[1:3] == ["attestation", "verify"], "selection never uploads"
        bundle = Path(arguments[arguments.index("--bundle") + 1]).name
        verified.append(bundle)
        is_match = has_matching_proof and bundle == "10-1.sigstore.json"
        return _verification(wheel, newer_exit, is_match=is_match)

    if has_matching_proof:
        _, selected = recovery._select_provenance(
            plan,
            identity,
            ReleaseAdapter(
                runner, distribution_directory=tmp_path, evidence_directory=directory
            ),
        )
        assert selected == {"10-1.sigstore.json": assets["10-1.sigstore.json"]}, (
            "select only the exact successfully verified subject"
        )
        assert verified == ["20-1.sigstore.json", "10-1.sigstore.json"], (
            "an unrelated candidate does not stop older proof selection"
        )
    else:
        with pytest.raises(
            ReleaseAssetError, match="no matching verified provenance"
        ) as failure:
            recovery._select_provenance(
                plan,
                identity,
                ReleaseAdapter(
                    runner,
                    distribution_directory=tmp_path,
                    evidence_directory=directory,
                ),
            )
        assert f"{3 if newer_exit else 0} verifier failure(s)" in str(failure.value), (
            "report failed verification separately from verified subject mismatches"
        )
        assert len(verified) == 3, "exhaust candidates before refusing the distribution"


def test_invalid_verifier_json_is_a_release_boundary_error(tmp_path: Path) -> None:
    """Transport decoding failures cannot leak into recovery policy."""
    adapter = ReleaseAdapter(
        lambda _: Result(0, "not-json", ""), distribution_directory=tmp_path
    )
    identity = ProvenancePolicy("owner/repo", "ref", "sha", "workflow", "predicate")
    with pytest.raises(ReleaseAssetError, match="invalid verifier JSON"):
        adapter.verify("wheel.whl", "proof.json", identity)
