"""Read release workflow identity and paths at CLI composition time.

The helpers validate required values, resolve the selected-proof exchange file
and escape workflow diagnostics. release_assets_cli supplies these values to
release policies and adapters so inner decisions do not read process state.
"""

import os
from pathlib import Path

from scripts.release_assets import ReleaseAssetError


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
    value = os.environ.get("PRERELEASE")
    prerelease = _required("PRERELEASE").lower() if value is None else value.lower()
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


def workflow_run_id() -> str:
    """Read the diagnostic run identity, e.g. local execution returns "local".

    Returns
    -------
    str
        Workflow run identifier or the local fallback.
    """
    return os.environ.get("GITHUB_RUN_ID", "local")
