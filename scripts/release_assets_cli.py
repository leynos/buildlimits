"""Run the release workflow's bounded Cyclopts commands.

`.github/workflows/release.yml` invokes this module with
`python -m scripts.release_assets_cli`. `collect` validates and copies the
attested pair, `stage-pypi` stages files absent from PyPI, `ensure-draft`
reconciles the GitHub draft and its provenance, and `publish-release` performs
the final checks before publication. This adapter composes the validation,
index, command, digest, recovery, and phase helpers; it owns workflow
environment and output effects.
"""

import json
import os
import re
import shutil
import sys
import tempfile
import time
import typing as typ
from http import HTTPStatus
from pathlib import Path

from cyclopts import App

from scripts.release_assets import (
    PypiFile,
    ReleaseAssetError,
    collect_distributions,
    missing_names,
    parse_github_asset_digests,
    sha256_file,
)
from scripts.release_commands import (
    require_success,
    run_command,
)
from scripts.release_curl import SIMPLE_INDEX_CURL_ARGUMENTS
from scripts.release_digests import (
    require_github_release_digests,
    require_local_distribution_digests,
)
from scripts.release_index import IndexPolicy, poll_index
from scripts.release_phase import phase
from scripts.release_recovery import (
    ReleaseIdentity,
    execute_recovery,
    plan_recovery,
    require_bundles,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_SIMPLE_ACCEPT = "application/vnd.pypi.simple.v1+json"
# PyPI's index may lag after upload; allow a bounded window for its files to appear.
_INDEX_ATTEMPTS = 12
_INDEX_RETRY_DELAY_SECONDS = 5
_DRAFT_LOOKUP_ATTEMPTS = 3
_DRAFT_LOOKUP_DELAY_SECONDS = 2


def _required(name: str) -> str:
    """Return a required workflow environment value.

    Returns
    -------
    str

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    value = os.environ.get(name)
    if value is None or not value.strip():
        msg = f"required environment variable {name} is missing"
        raise ReleaseAssetError(msg)
    return value


def _escape_workflow_command_data(value: str) -> str:
    """Escape untrusted text before placing it in a workflow command.

    Returns
    -------
    str
    """
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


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
    """Return the HTTP status and the PEP 691 body for a successful lookup.

    Returns
    -------
    tuple[int, str]

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    # Curl can truncate a partial response on retry only with seekable output.
    with tempfile.TemporaryDirectory() as directory:
        response = Path(directory) / "index.json"
        result = run_command([
            *SIMPLE_INDEX_CURL_ARGUMENTS,
            "--header",
            f"Accept: {_SIMPLE_ACCEPT}",
            "--output",
            str(response),
            url,
        ])
        require_success(result, "curl Simple index request")
        try:
            status = int(result.stdout)
        except ValueError as error:
            msg = "curl did not report an HTTP status for the Simple index"
            raise ReleaseAssetError(msg) from error
        body = response.read_text(encoding="utf-8") if status == HTTPStatus.OK else ""
    return status, body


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
        _fetch_index_once,
        time.sleep if sleep is None else sleep,
        time.monotonic if clock is None else clock,
        _INDEX_ATTEMPTS,
        _INDEX_RETRY_DELAY_SECONDS,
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
    require_local_distribution_digests(known, index)
    destination = Path(_required("STAGING_DIR"))
    _clear_directory(destination)
    _stage_missing(distributions, index, destination)


def _stage_missing(
    distributions: tuple[Path, ...], index: dict[str, PypiFile], destination: Path
) -> None:
    """Copy an already validated selection and report the upload decision."""
    remaining_names = set(
        missing_names((path.name for path in distributions), index.keys())
    )
    remaining = [path for path in distributions if path.name in remaining_names]
    for path in remaining:
        shutil.copyfile(path, destination / path.name)
        print(f"release staged={path.name}")
    _write_output("has-uploads", str(bool(remaining)).lower())
    if remaining:
        print(f"Staged {len(remaining)} distribution(s) for PyPI.")
    else:
        print("Every distribution is already on PyPI; skipping the upload.")


def _ensure_draft() -> None:
    """Create a draft release only when the tag has no release yet."""
    collect_distributions(Path(_required("DIST_DIR")))
    tag = _required("RELEASE_TAG")
    for attempt in range(_DRAFT_LOOKUP_ATTEMPTS):
        view = run_command(["gh", "release", "view", tag, "--json", "tagName"])
        if view.returncode == 0:
            print(f"Reusing the existing release for {tag}.")
            return
        diagnostic = f"{view.stdout}\n{view.stderr}".casefold()
        if "not found" not in diagnostic and "404" not in diagnostic:
            require_success(view, "gh release view")
        if attempt + 1 < _DRAFT_LOOKUP_ATTEMPTS:
            print(
                f"GitHub draft not found; retry {attempt + 1}/{_DRAFT_LOOKUP_ATTEMPTS}"
            )
            print(f"Retry delay: {_DRAFT_LOOKUP_DELAY_SECONDS}s")
            time.sleep(_DRAFT_LOOKUP_DELAY_SECONDS)

    create = run_command([
        "gh",
        "release",
        "create",
        tag,
        "--draft",
        "--verify-tag",
        "--generate-notes",
        "--title",
        tag,
    ])
    require_success(create, "gh release create")
    print(f"Created a draft release for {tag}.")


def _release_assets(tag: str, expected: cabc.Collection[str]) -> dict[str, str | None]:
    """Read release asset names and digests with the GitHub CLI.

    Returns
    -------
    dict[str, str | None]

    Raises
    ------
    ReleaseAssetError
        If public or carrying assets outside the release contract.
    """
    result = run_command(["gh", "release", "view", tag, "--json", "assets,isDraft"])
    require_success(result, "gh release view")
    assets = parse_github_asset_digests(result.stdout)
    if json.loads(result.stdout).get("isDraft") is not True:
        msg = "release must be a draft before reconciliation"
        raise ReleaseAssetError(msg)
    for name in assets.keys() - set(expected):
        if not re.fullmatch(r"[0-9]+-[0-9]+\.sigstore\.json", name):
            msg = "unexpected asset on GitHub release"
            raise ReleaseAssetError(msg)
    return assets


def _prerelease_flag() -> str:
    """Return the validated ``PRERELEASE`` workflow value.

    Returns
    -------
    str

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    prerelease = _required("PRERELEASE").lower()
    if prerelease not in {"true", "false"}:
        msg = "PRERELEASE must be either true or false"
        raise ReleaseAssetError(msg)
    return prerelease


def _proofs_path() -> Path:
    """Resolve the workflow's selected-proof exchange file.

    Returns
    -------
    Path
        An explicitly configurable path, defaulting beside DIST_DIR.
    """
    return Path(
        os.environ.get(
            "PROOFS_PATH", str(Path(_required("DIST_DIR")).parent / "proofs.json")
        )
    )


def _draft() -> dict[str, str]:
    """Resolve canonical bytes and verify evidence before entering PyPI.

    Returns
    -------
    dict[str, str]
        Selected proof digests also written to the workflow exchange file.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    _ensure_draft()
    tag = _required("RELEASE_TAG")
    files = collect_distributions(Path(_required("DIST_DIR")))
    names = [path.name for path in files]
    plan = plan_recovery(
        tag,
        files,
        _read_index(_required("SIMPLE_INDEX_URL")),
        _release_assets(tag, names),
    )
    selected = execute_recovery(
        plan,
        ReleaseIdentity(
            _required("GITHUB_REPOSITORY"),
            _required("GITHUB_REF"),
            _required("GITHUB_SHA"),
        ),
    )
    assets = _release_assets(tag, names)
    require_bundles(selected, assets)
    if any(assets.get(path.name) != sha256_file(path) for path in files):
        msg = "GitHub draft differs from verified release"
        raise ReleaseAssetError(msg)
    _proofs_path().write_text(json.dumps(selected), encoding="utf-8")
    return selected


def _publish_release() -> None:
    """Verify both destinations and preserved bundles before publication."""
    tag = _required("RELEASE_TAG")
    distributions = collect_distributions(Path(_required("DIST_DIR")))
    names = [path.name for path in distributions]
    index = _read_index(_required("SIMPLE_INDEX_URL"), names)
    require_local_distribution_digests(distributions, index)
    assets = _release_assets(tag, names)
    selected = json.loads(_proofs_path().read_text(encoding="utf-8"))
    require_bundles(selected, assets)
    require_github_release_digests(names, index, assets, next(iter(selected)))
    prerelease = _prerelease_flag()
    require_success(
        run_command([
            "gh",
            "release",
            "edit",
            tag,
            "--draft=false",
            f"--prerelease={prerelease}",
        ]),
        "gh release edit",
    )
    print(f"Published release {tag} with PyPI's distribution bytes.")


app = App()
app.command(phase("collect", _collect), name="collect")
app.command(phase("stage-pypi", _stage_pypi), name="stage-pypi")
app.command(phase("ensure-draft", _draft), name="ensure-draft")
app.command(phase("publish-release", _publish_release), name="publish-release")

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
