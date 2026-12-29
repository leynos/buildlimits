"""Guard the complete verifier identity mapping and explicit draft writes."""

import json
from pathlib import Path
from unittest import mock

import pytest

from scripts.release_assets import ReleaseAssetError
from scripts.release_commands import Result
from scripts.release_draft import DraftPolicy, create_draft_if_absent
from scripts.release_gateway import GitHubReleaseClient
from scripts.release_ports import DraftOperations, ProvenancePolicy
from scripts.release_queries import DraftState, lookup_draft, release_assets
from scripts.release_store import ArtefactStore
from scripts.release_verifier import ProvenanceVerifier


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
    adapter = ProvenanceVerifier(run, ArtefactStore(tmp_path, evidence))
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
        if arguments[1] == "api":
            assert arguments[-1] == "repos/owner/project/releases?per_page=100", (
                "bind repository"
            )
            assert "--paginate" in arguments and "--slurp" in arguments, (
                "read every page"
            )
            pages = [[], [{"tag_name": "v3", "draft": True}]] if found else [[]]
            return Result(0, json.dumps(pages), "")
        assert arguments[1:3] == ["release", "view"], "queries must remain read-only"
        return Result(0, '{"assets": [], "isDraft": true}', "")

    expected_state = DraftState.FOUND if found else DraftState.ABSENT
    assert lookup_draft("v3", "owner/project", run) is expected_state, (
        "lookup preserves presence"
    )
    assert release_assets("v3", run) == ({}, True), "asset read preserves draft state"
    assert len(commands) == 2, "each query performs exactly one read"


@pytest.mark.parametrize("found", [True, False])
def test_draft_command_writes_only_after_absent_reads(*, found: bool) -> None:
    """The injected budget governs reads before one explicit creation."""
    sleeps: list[float] = []
    reports: list[str] = []
    adapter = mock.create_autospec(DraftOperations, instance=True, spec_set=True)
    adapter.draft_exists.return_value = DraftState.FOUND if found else DraftState.ABSENT
    create_draft_if_absent(
        "v3", adapter, DraftPolicy(2, 0.5, sleeps.append, reports.append)
    )
    expected_reads = 1 if found else 2
    assert adapter.draft_exists.call_args_list == [mock.call("v3")] * expected_reads, (
        "presence reads use the injected retry budget"
    )
    if found:
        adapter.create_draft.assert_not_called()
    else:
        adapter.create_draft.assert_called_once_with("v3")
    assert sleeps == ([] if found else [0.5]), "delay occurs only between reads"
    assert reports[-1].startswith("Reusing" if found else "Created"), (
        "terminal report identifies the actual draft decision"
    )


def test_unknown_draft_failure_with_404_text_never_creates() -> None:
    """An inaccessible repository cannot authorize creating a draft."""
    fail = mock.Mock(
        return_value=Result(1, "", "proxy 404: repository authentication failed")
    )
    with pytest.raises(ReleaseAssetError, match="failed"):
        create_draft_if_absent(
            "v3",
            GitHubReleaseClient(fail, ArtefactStore(), "owner/project"),
            DraftPolicy(2, 0, lambda _: None, lambda _: None),
        )
    assert all("create" not in call.args[0] for call in fail.call_args_list), (
        "unknown presence forbids writes"
    )


@pytest.mark.parametrize(
    "body",
    ['{"message": "404"}', "[{}]", "[[{}]]", "[]", '[[{"tag_name": ""}]]', "not-json"],
)
def test_malformed_successful_inventory_cannot_create(body: str) -> None:
    """Successful status without a complete release inventory is insufficient."""
    runner = mock.Mock(return_value=Result(0, body, ""))
    adapter = GitHubReleaseClient(runner, ArtefactStore(), "owner/project")
    with pytest.raises(ReleaseAssetError, match="invalid GitHub release inventory"):
        create_draft_if_absent(
            "v3", adapter, DraftPolicy(2, 0, lambda _: None, lambda _: None)
        )
    assert runner.call_count == 1, "invalid inventory aborts before retry or write"
