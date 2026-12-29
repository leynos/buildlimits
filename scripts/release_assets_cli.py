"""Run the release workflow's bounded Cyclopts commands.

`.github/workflows/release.yml` invokes this module with
`python -m scripts.release_assets_cli`. `collect` validates and copies the
attested pair, `stage-pypi` stages files absent from PyPI, `ensure-draft`
creates or reuses the draft. `recover-release` reconciles bytes and proofs.
`publish-release` performs
the final checks before publication. This adapter composes the validation,
index, command, digest, recovery, and phase helpers; it owns workflow
environment and output effects.
"""

import json
import shutil
import sys
import time
import typing as typ
from pathlib import Path

from cyclopts import App

from scripts.release_assets import (
    PypiFile,
    ReleaseAssetError,
    missing_names,
)
from scripts.release_commands import run_command
from scripts.release_composition import recovery_ports
from scripts.release_digests import (
    require_github_release_digests,
    require_local_distribution_digests,
    require_matching_digests,
)
from scripts.release_draft import DraftPolicy, create_draft_if_absent
from scripts.release_environment import (
    _escape_workflow_command_data,
    _prerelease_flag,
    _proofs_path,
    _required,
    workflow_run_id,
)
from scripts.release_files import collect_distributions, sha256_file
from scripts.release_gateway import GitHubReleaseClient
from scripts.release_index import IndexPolicy, poll_index
from scripts.release_phase import PhaseContext, phase
from scripts.release_ports import ProvenancePolicy
from scripts.release_queries import (
    fetch_index_once,
    read_inventory,
    release_assets,
)
from scripts.release_recovery import (
    execute_recovery,
    plan_recovery,
    require_bundles,
    require_draft_assets,
)
from scripts.release_store import ArtefactStore

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# PyPI's index may lag after upload; allow a bounded window for its files to appear.
_INDEX_ATTEMPTS = 12
_INDEX_RETRY_DELAY_SECONDS = 5
_DRAFT_LOOKUP_DELAY_SECONDS = 2
_DRAFT_LOOKUP_ATTEMPTS = 3


def _clear_directory(directory: Path) -> None:
    """Create an empty staging directory, refusing nested stale entries.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    directory.mkdir(parents=True, exist_ok=True)
    entries = list(directory.iterdir())
    nested = next((entry for entry in entries if entry.is_dir()), None)
    if nested is not None:
        msg = f"staging directory contains a nested entry: {nested}"
        raise ReleaseAssetError(msg)
    for entry in entries:
        entry.unlink()


def _copy_distributions(source: Path, destination: Path) -> None:
    """Validate a source directory and copy its distributions into a clean one."""
    files = collect_distributions(source)
    if source.resolve() == destination.resolve():
        return
    _clear_directory(destination)
    for path in files:
        shutil.copyfile(path, destination / path.name)


def _fetch_index_once(url: str) -> tuple[int, str]:
    """Fetch a response, for example a missing project returns (404, "").

    Returns
    -------
    tuple[int, str]
        HTTP status and successful response body.
    """
    return fetch_index_once(url, run_command)


def _read_index(
    url: str,
    expected: cabc.Collection[str] = (),
    *,
    sleep: cabc.Callable[[float], None] | None = None,
    clock: cabc.Callable[[], float] | None = None,
) -> dict[str, PypiFile]:
    """Read PyPI's index, polling briefly when a just-uploaded file is absent.

    Returns
    -------
    dict[str, PypiFile]

    """
    policy = IndexPolicy(
        lambda location: read_inventory(location, _fetch_index_once),
        time.sleep if sleep is None else sleep,
        time.monotonic if clock is None else clock,
        _INDEX_ATTEMPTS,
        _INDEX_RETRY_DELAY_SECONDS,
        print,
    )
    return poll_index(url, expected, policy)


def _write_output(name: str, value: str) -> None:
    """Append one scalar value to the GitHub Actions output file."""
    with Path(_required("GITHUB_OUTPUT")).open("a", encoding="utf-8") as output:
        output.write(f"{name}={value}\n")


def _collect() -> None:
    """Validate and stage the build artefact for attestation."""
    source = Path(_required("SOURCE_DIR"))
    destination = Path(_required("DIST_DIR"))
    _copy_distributions(source, destination)
    print(f"Collected {len(collect_distributions(destination))} release artefacts.")


def _stage_pypi() -> None:
    """Stage only distributions PyPI's Simple index does not already list."""
    distributions = collect_distributions(Path(_required("DIST_DIR")))
    index = _read_index(_required("SIMPLE_INDEX_URL"))
    known = tuple(path for path in distributions if path.name in index)
    require_local_distribution_digests({p.name: sha256_file(p) for p in known}, index)
    destination = Path(_required("STAGING_DIR"))
    _clear_directory(destination)
    remaining = _stage_missing(distributions, index, destination)
    for name in remaining:
        print(f"release staged={name}")
    _write_output("has-uploads", str(bool(remaining)).lower())
    if remaining:
        print(f"Staged {len(remaining)} distribution(s) for PyPI.")
    else:
        print("Every distribution is already on PyPI; skipping the upload.")


def _stage_missing(
    distributions: tuple[Path, ...], index: dict[str, PypiFile], destination: Path
) -> list[str]:
    """Copy absent archives, e.g. an existing PyPI wheel is not copied.

    Returns
    -------
    list[str]
        Filenames actually copied into the staging directory.
    """
    remaining_names = set(
        missing_names((path.name for path in distributions), index.keys())
    )
    remaining = [path for path in distributions if path.name in remaining_names]
    for path in remaining:
        shutil.copyfile(path, destination / path.name)
    return [path.name for path in remaining]


def _ensure_draft(*, sleep: cabc.Callable[[float], None] | None = None) -> None:
    """Compose the draft adapter with workflow identity and bounded retries."""
    create_draft_if_absent(
        _required("RELEASE_TAG"),
        GitHubReleaseClient(
            run_command, ArtefactStore(), _required("GITHUB_REPOSITORY"), print
        ),
        DraftPolicy(
            _DRAFT_LOOKUP_ATTEMPTS,
            _DRAFT_LOOKUP_DELAY_SECONDS,
            time.sleep if sleep is None else sleep,
            print,
        ),
    )


def _release_assets(tag: str, expected: cabc.Collection[str]) -> dict[str, str | None]:
    """Read draft inventory, for example a draft without assets returns {}.

    Returns
    -------
    dict[str, str | None]
        Asset names and advertised digests.
    """
    assets, is_draft = release_assets(tag, run_command)
    return require_draft_assets(assets, expected, is_draft=is_draft)


def _recover_release() -> dict[str, str]:
    """Resolve canonical bytes and return verified provenance for PyPI.

    Returns
    -------
    dict[str, str]
        Selected proof digests for the command adapter to persist.

    """
    tag = _required("RELEASE_TAG")
    files = collect_distributions(Path(_required("DIST_DIR")))
    names = [path.name for path in files]
    plan = plan_recovery(
        tag,
        tuple(path.name for path in files),
        _read_index(_required("SIMPLE_INDEX_URL")),
        _release_assets(tag, names),
    )
    for name, source in plan.sources.items():
        print(f"release distribution={name} source={source}")
    selected = execute_recovery(
        plan,
        ProvenancePolicy(
            _required("GITHUB_REPOSITORY"),
            _required("GITHUB_REF"),
            _required("GITHUB_SHA"),
            f"{_required('GITHUB_REPOSITORY')}/.github/workflows/release.yml",
            "https://slsa.dev/provenance/v1",
        ),
        adapter=recovery_ports(
            run_command,
            ArtefactStore(
                Path(_required("DIST_DIR")), Path(_required("ATTESTATIONS_DIR"))
            ),
            _required("GITHUB_REPOSITORY"),
            print,
        ),
    )
    assets = _release_assets(tag, names)
    require_bundles(selected, assets)
    require_matching_digests({path.name: sha256_file(path) for path in files}, assets)
    return selected


def _save_recovery() -> None:
    """Persist the selected proof inventory for the final workflow phase."""
    _proofs_path().write_text(json.dumps(_recover_release()), encoding="utf-8")


def _publish_release() -> None:
    """Verify both destinations and preserved bundles before publication."""
    tag = _required("RELEASE_TAG")
    distributions = collect_distributions(Path(_required("DIST_DIR")))
    names = [path.name for path in distributions]
    index = _read_index(_required("SIMPLE_INDEX_URL"), names)
    require_local_distribution_digests(
        {p.name: sha256_file(p) for p in distributions}, index
    )
    assets = _release_assets(tag, names)
    selected = json.loads(_proofs_path().read_text(encoding="utf-8"))
    require_bundles(selected, assets)
    for bundle_name in selected:
        require_github_release_digests(names, index, assets, bundle_name)
    prerelease = _prerelease_flag()
    GitHubReleaseClient(
        run_command, ArtefactStore(), _required("GITHUB_REPOSITORY"), print
    ).publish(tag, prerelease=prerelease == "true")
    print(f"Published release {tag} with PyPI's distribution bytes.")


def _workflow_phase(
    name: str, action: cabc.Callable[[], object]
) -> cabc.Callable[[], None]:
    """Compose diagnostics, e.g. collect reports its workflow run identity.

    Returns
    -------
    cabc.Callable[[], None]
        Action wrapper with all process dependencies supplied explicitly.
    """
    return phase(
        name,
        action,
        PhaseContext(
            workflow_run_id(), time.monotonic, lambda line: print(line, flush=True)
        ),
    )


app = App()
app.command(_workflow_phase("collect", _collect), name="collect")
app.command(_workflow_phase("stage-pypi", _stage_pypi), name="stage-pypi")
app.command(_workflow_phase("ensure-draft", _ensure_draft), name="ensure-draft")
app.command(_workflow_phase("recover-release", _save_recovery), name="recover-release")
app.command(
    _workflow_phase("publish-release", _publish_release), name="publish-release"
)

if __name__ == "__main__":
    try:
        app()
    except (OSError, ValueError) as error:
        diagnostic = _escape_workflow_command_data(str(error) or type(error).__name__)
        print(
            f"::error::{diagnostic}",
            file=sys.stderr,
        )
        raise SystemExit(1) from error
