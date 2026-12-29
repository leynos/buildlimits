"""Check explicit release timing and filesystem command boundaries."""

import os
from pathlib import Path
from unittest import mock

import pytest

from scripts import release_assets_cli as cli
from scripts.release_assets import PypiFile, ReleaseAssetError
from scripts.release_commands import Result
from scripts.release_draft import DraftPolicy
from scripts.release_phase import PhaseContext, phase
from scripts.release_restorer import PypiRestorer
from scripts.release_retry import pause_retry
from scripts.release_store import ArtefactStore


@pytest.mark.parametrize("fails", [False, True])
def test_phase_uses_supplied_clock_run_and_report(*, fails: bool) -> None:
    """Success and failure both report deterministic effects and preserve errors."""
    error = ValueError("refused")
    action = mock.Mock(side_effect=error if fails else None)
    readings = iter([10.0, 12.5])
    reports: list[str] = []
    wrapped = phase(
        "collect",
        action,
        PhaseContext("run-42", lambda: next(readings), reports.append),
    )
    if fails:
        with pytest.raises(ValueError, match="refused") as refusal:
            wrapped()
        assert refusal.value is error, "phase must re-raise the original action error"
    else:
        wrapped()
    action.assert_called_once_with()
    outcome = "failed" if fails else "success"
    assert reports == [
        f"release phase=collect outcome={outcome} elapsed_seconds=2.500 run=run-42"
    ], "all diagnostic dependencies come from the supplied phase context"


@pytest.mark.parametrize("attempt", [0, 1, 2])
def test_retry_waits_only_between_budgeted_attempts(attempt: int) -> None:
    """The final attempt emits no retry and performs no additional sleep."""
    sleeps: list[float] = []
    reports: list[str] = []
    policy = DraftPolicy(3, 0.5, sleeps.append, reports.append)
    pause_retry("lookup", attempt, policy)
    assert sleeps == ([0.5] if attempt < 2 else []), "sleep only before another attempt"
    expected = (
        [f"lookup; retry {attempt + 1}/3", "Retry delay: 0.5s"] if attempt < 2 else []
    )
    assert reports == expected, "only pending retries have delay diagnostics"


def test_stage_copy_has_only_filesystem_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Copying candidates requires no workflow output file and prints nothing."""
    wheel = tmp_path / "wheel.whl"
    wheel.write_bytes(b"wheel bytes")
    destination = tmp_path / "stage"
    destination.mkdir()
    monkeypatch.delitem(os.environ, "GITHUB_OUTPUT", raising=False)
    copied = cli._stage_missing((wheel,), {}, destination)
    assert copied == [wheel.name], "return names for outer reporting"
    assert (destination / wheel.name).read_bytes() == b"wheel bytes", "copy exact bytes"
    assert not capsys.readouterr().out, "the filesystem command emits no diagnostics"


def test_restoration_checks_bytes_in_the_distribution_directory(tmp_path: Path) -> None:
    """A successful download with incorrect bytes cannot replace a release."""
    entry = PypiFile("0" * 64, "https://example.org/pkg.whl")
    destination = tmp_path / "pkg.whl"

    def download(arguments: list[str], *, timeout: float) -> Result:
        assert arguments[-2:] == [str(destination), entry.url], (
            "use the configured store"
        )
        assert timeout > 0, "bound the download"
        destination.write_bytes(b"unexpected content")
        return Result(returncode=0, stdout="", stderr="")

    restorer = PypiRestorer(download, ArtefactStore(tmp_path))
    with pytest.raises(ReleaseAssetError, match="download digest mismatch"):
        restorer.restore_pypi(entry, destination.name)
