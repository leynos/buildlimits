"""Pin the release phase and distribution diagnostic vocabulary."""

import re
import typing as typ
from pathlib import Path

from scripts import release_assets_cli as cli
from scripts.release_assets import PypiFile
from scripts.release_files import sha256_file
from scripts.release_phase import PhaseContext, phase

if typ.TYPE_CHECKING:
    import pytest
    from syrupy.assertion import SnapshotAssertion

_DISTRIBUTIONS = (
    "first.whl",
    "second.tar.gz",
    "third.whl",
)
_PROOF = "42-7.sigstore.json"


def _redact_release_values(lines: list[str], names: tuple[str, ...]) -> list[str]:
    """Hide per-release values while retaining each diagnostic's vocabulary.

    For example, a run name and elapsed value become ``<run>`` and
    ``<seconds>`` while ``outcome=success`` remains visible in the snapshot.

    Returns
    -------
    list[str]
        Diagnostic lines with release-specific values replaced by placeholders.
    """
    redacted = []
    for line in lines:
        for name in names:
            line = line.replace(name, "<distribution>")
        line = re.sub(r"\b[0-9a-f]{64}\b", "<sha256>", line)
        line = re.sub(r"elapsed_seconds=[^ ]+", "elapsed_seconds=<seconds>", line)
        line = re.sub(r"run=[^ ]+", "run=<run>", line)
        redacted.append(line)
    return redacted


def test_recovery_reports_stable_phase_and_origin_vocabulary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    snapshot: SnapshotAssertion,
) -> None:
    """A recovery run names each selected origin and its terminal phase."""
    distribution_paths = tuple(tmp_path / name for name in _DISTRIBUTIONS)
    for path, contents in zip(
        distribution_paths, (b"pypi", b"github", b"local"), strict=True
    ):
        path.write_bytes(contents)
    local_digests = {path.name: sha256_file(path) for path in distribution_paths}
    index = {
        distribution_paths[0].name: PypiFile(
            local_digests[distribution_paths[0].name],
            "https://files.pythonhosted.org/buildlimits",
        )
    }
    draft_assets = {
        distribution_paths[1].name: local_digests[distribution_paths[1].name]
    }
    assets = {
        **local_digests,
        _PROOF: "e" * 64,
    }
    environment = {
        "RELEASE_TAG": "v1.0.0",
        "DIST_DIR": str(tmp_path),
        "ATTESTATIONS_DIR": str(tmp_path / "attestations"),
        "SIMPLE_INDEX_URL": "https://pypi.org/simple/buildlimits/",
        "GITHUB_REPOSITORY": "leynos/buildlimits",
        "GITHUB_REF": "refs/tags/v1.0.0",
        "GITHUB_SHA": "f" * 40,
    }
    reports: list[str] = []
    readings = iter((8.0, 8.25))
    inventories = iter((draft_assets, assets))
    proof_file = tmp_path / "recovery-proofs.json"

    monkeypatch.setattr(cli, "_required", environment.__getitem__)
    monkeypatch.setattr(cli, "_proofs_path", lambda: proof_file)
    monkeypatch.setattr(
        cli, "collect_distributions", lambda _directory: distribution_paths
    )
    monkeypatch.setattr(cli, "_read_index", lambda _url: index)
    monkeypatch.setattr(cli, "_release_assets", lambda _tag, _names: next(inventories))
    monkeypatch.setattr(
        cli, "execute_recovery", lambda *_args, **_kwargs: {_PROOF: "e" * 64}
    )

    wrapped = phase(
        "recover-release",
        cli._save_recovery,
        PhaseContext("run-019", lambda: next(readings), reports.append),
    )
    wrapped()

    assert proof_file.exists(), "the wrapped recovery action completed"
    distribution_lines = capsys.readouterr().out.splitlines()
    assert [line.rsplit("source=", maxsplit=1)[-1] for line in distribution_lines] == [
        "PyPI",
        "GitHub",
        "local",
    ], "the CLI reports each policy-selected origin"
    assert reports[0].split(" outcome=")[1].split()[0] == "success", (
        "the phase reporter records the action outcome"
    )

    actual = _redact_release_values([*distribution_lines, *reports], _DISTRIBUTIONS)
    assert actual == snapshot, "the stable diagnostic fields stay closed"
