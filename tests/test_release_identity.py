"""Guard the complete verifier identity mapping and explicit draft writes."""

from pathlib import Path
from unittest import mock

import pytest

from scripts.release_commands import Result
from scripts.release_draft import DraftPolicy, create_draft_if_absent
from scripts.release_gateway import ReleaseAdapter
from scripts.release_ports import ProvenancePolicy
from scripts.release_queries import DraftState, lookup_draft, release_assets


def test_verifier_arguments_preserve_every_policy_value(tmp_path: Path) -> None:
    """Distinct identity values detect swapped flags as well as missing flags."""
    wheel = tmp_path / "artefact.whl"
    wheel.write_bytes(b"wheel")
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    run = mock.Mock(return_value=Result(0, "[]", ""))

    identity = ProvenancePolicy(
        "owner/project",
        "refs/tags/v3",
        "abc123",
        "owner/project/.github/workflows/release.yml",
        "https://slsa.dev/provenance/v1",
    )
    adapter = ReleaseAdapter(
        run, distribution_directory=tmp_path, evidence_directory=evidence
    )
    assert not adapter.verify(wheel.name, "1-2.sigstore.json", identity), (
        "an empty verified subject list cannot match the distribution"
    )
    expected_arguments = [
        "gh",
        "attestation",
        "verify",
        str(wheel),
        "--bundle",
        str(evidence / "1-2.sigstore.json"),
        "--repo",
        identity.repository,
        "--signer-workflow",
        identity.signer_workflow,
        "--source-ref",
        identity.ref,
        "--source-digest",
        identity.sha,
        "--predicate-type",
        identity.predicate_type,
        "--deny-self-hosted-runners",
        "--format",
        "json",
    ]
    assert run.call_args_list == [((expected_arguments,), {})], (
        "every identity value and refusal flag must reach the verifier unchanged"
    )


@pytest.mark.parametrize("found", [True, False])
def test_query_paths_never_create_releases(*, found: bool) -> None:
    """Presence and asset reads cannot call a write command."""
    commands: list[list[str]] = []

    def run(arguments: list[str]) -> Result:
        """Refuse any mutation and supply one bounded lookup result."""
        commands.append(arguments)
        assert arguments[1:3] == ["release", "view"], "queries must remain read-only"
        if arguments[-1] == "assets,isDraft":
            return Result(0, '{"assets": [], "isDraft": true}', "")
        return Result(0, "{}", "") if found else Result(1, "", "404 not found")

    expected_state = DraftState.FOUND if found else DraftState.ABSENT
    assert lookup_draft("v3", run) is expected_state, "lookup preserves presence"
    assert release_assets("v3", run) == ({}, True), "asset read preserves draft state"
    assert len(commands) == 2, "each query performs exactly one read"


@pytest.mark.parametrize("found", [True, False])
def test_draft_command_writes_only_after_absent_reads(*, found: bool) -> None:
    """The injected budget governs reads before one explicit creation."""
    commands: list[list[str]] = []
    sleeps: list[float] = []
    reports: list[str] = []

    def run(arguments: list[str]) -> Result:
        """Capture reads and the sole permitted draft creation."""
        commands.append(arguments)
        if arguments[2] == "view" and not found:
            return Result(1, "", "404")
        return Result(0, "{}", "")

    create_draft_if_absent(
        "v3", ReleaseAdapter(run), DraftPolicy(2, 0.5, sleeps.append, reports.append)
    )
    expected = [["gh", "release", "view", "v3", "--json", "tagName"]]
    if not found:
        expected = expected * 2 + [
            [
                "gh",
                "release",
                "create",
                "v3",
                "--draft",
                "--verify-tag",
                "--generate-notes",
                "--title",
                "v3",
            ]
        ]
    assert commands == expected, "creation follows only the exhausted absent reads"
    assert sleeps == ([] if found else [0.5]), "delay occurs only between reads"
    assert reports[-1].startswith("Reusing" if found else "Created"), (
        "terminal report identifies the actual draft decision"
    )
