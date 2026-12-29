"""Exercise guarded publication decisions through the real release CLI.

The simulated hosts from test_release_recovery let release_assets_cli exercise
remote failures and refuse unsafe changes without connecting to a registry.
"""

from pathlib import Path

import pytest
from test_release_recovery import PAIR, SOURCE, WHEEL, Hosts
from test_release_recovery import hosts as hosts

from scripts import release_assets_cli as cli
from scripts.release_assets import ReleaseAssetError
from scripts.release_commands import Result


@pytest.mark.parametrize("prerelease", ["true", "false", "maybe", "", "  "])
def test_publish_release_uses_requested_prerelease_flag(
    hosts: Hosts,
    monkeypatch: pytest.MonkeyPatch,
    prerelease: str,
) -> None:
    """Pass the tag classification through to the GitHub release edit."""
    monkeypatch.setenv("PRERELEASE", prerelease)
    for command in ("ensure-draft", "recover-release"):
        cli.app([command], result_action="return_value")
    hosts.pypi.update(PAIR)

    if prerelease not in {"true", "false"}:
        with pytest.raises(
            ReleaseAssetError, match="PRERELEASE must be either true or false"
        ):
            cli._publish_release()
        assert not hosts.edits, "invalid flags cannot reach a publication command"
        return
    cli._publish_release()

    assert hosts.edits == [["v1.0.0", "--draft=false", f"--prerelease={prerelease}"]], (
        "release guard preserves the expected state"
    )


@pytest.mark.parametrize("phase", ["stage-pypi", "publish-release"])
def test_local_bytes_must_match_already_published_pypi_digest(
    hosts: Hosts, phase: str
) -> None:
    """Do not stage or publish local files that disagree with PyPI."""
    if phase == "publish-release":
        cli._ensure_draft()
        cli._save_recovery()
    hosts.pypi.update({WHEEL: b"different wheel", SOURCE: PAIR[SOURCE]})

    with pytest.raises(ReleaseAssetError, match="differ"):
        {"stage-pypi": cli._stage_pypi, "publish-release": cli._publish_release}[
            phase
        ]()

    assert not hosts.published, "a PyPI digest mismatch must keep the release private"
    if phase == "stage-pypi":
        assert not Path("stage").exists(), "reject before creating the staging area"


@pytest.mark.parametrize(
    ("origin", "result", "message"),
    [
        ("github", None, "downloaded GitHub bytes differ"),
        ("pypi", None, "download digest mismatch"),
        (None, Result(7, "", "network unavailable"), "exit 7"),
        (None, Result(0, "not-a-status", ""), "did not report an HTTP status"),
        (None, Result(0, "500", ""), "HTTP 500"),
    ],
)
def test_remote_failures_refuse_every_recovery_upload(
    hosts: Hosts, origin: str | None, result: Result | None, message: str
) -> None:
    """Corrupt bytes and invalid index responses prevent all release mutation."""
    hosts.draft = True
    if result is not None:
        hosts.index_result = result
    elif origin == "github":
        hosts.assets[WHEEL] = b"published wheel"
        hosts.github_downloads[WHEEL] = b"corrupt wheel"
    else:
        hosts.pypi[WHEEL] = b"published wheel"
        hosts.pypi_downloads[WHEEL] = b"corrupt wheel"

    cli._ensure_draft()
    with pytest.raises(ReleaseAssetError, match=message):
        cli._save_recovery()
    assert not hosts.uploads, "remote failures precede every upload"
    assert not hosts.published, "remote failures leave the release private"
