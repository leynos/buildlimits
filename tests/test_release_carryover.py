"""Retain the original provenance when recovering previously published bytes."""

import json
from pathlib import Path

import pytest
from test_release_recovery import WHEEL, Hosts, digest, drive, proof, recover
from test_release_recovery import hosts as hosts


@pytest.mark.parametrize("origin", ["github", "pypi", "both"])
def test_carry_over_verified_previous_bytes(hosts: Hosts, origin: str) -> None:
    """An interrupted attempt binds the old wheel to its own proof."""
    earlier = {WHEEL: b"older"}
    hosts.draft = True
    hosts.assets["9-1.sigstore.json"] = proof(earlier)
    if origin != "github":
        hosts.pypi.update(earlier)
    if origin != "pypi":
        hosts.assets.update(earlier)
    recover()
    selected_proofs = json.loads(Path("dist/proofs.json").read_text(encoding="utf-8"))
    assert selected_proofs.get("9-1.sigstore.json") == digest(proof(earlier)), (
        "the carried-over wheel retains its own selected proof bytes"
    )
    assert (WHEEL, "9-1.sigstore.json") in hosts.verifications, (
        "the old wheel is verified with its original bundle"
    )
    assert hosts.assets[WHEEL] == earlier[WHEEL], "preserve canonical bytes"
    assert "9-1.sigstore.json" not in hosts.uploads, "never replace older evidence"
    drive("stage-pypi")
    if origin == "github":
        assert Path("stage", WHEEL).read_bytes() == earlier[WHEEL], (
            "carry over the verified wheel"
        )
