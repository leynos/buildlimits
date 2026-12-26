"""Bound the two external tools used by the release workflow."""

from __future__ import annotations

import asyncio
import typing as typ

from cuprum import Program, ProgramCatalogue, ProjectSettings, sh

from scripts.release_assets import ReleaseAssetError, sha256_file
from scripts.release_curl import PYPI_DOWNLOAD_CURL_ARGUMENTS

if typ.TYPE_CHECKING:
    from pathlib import Path

    from scripts.release_assets import PypiFile

_CATALOGUE = ProgramCatalogue(
    projects=(
        ProjectSettings(
            "release", (Program("curl"), Program("gh")), ("docs/releasing.md",), ()
        ),
    )
)


class Result(typ.NamedTuple):
    """Captured process output, normalized for Falcon's release driver."""

    returncode: int
    stdout: str
    stderr: str


async def _execute(arguments: list[str], deadline: float) -> Result:
    """Bound even a stalled client, for example a blocked GitHub API read.

    Returns
    -------
    Result
    """
    command = sh.make(Program(arguments[0]), catalogue=_CATALOGUE)
    async with asyncio.timeout(deadline):
        result = await command(*arguments[1:]).run()
    return Result(result.exit_code, result.stdout or "", result.stderr or "")


def run_command(arguments: list[str], *, timeout: float = 150) -> Result:
    """Run an allowlisted client, for example run_command(['gh', '--version']).

    Returns
    -------
    Result
    """
    return asyncio.run(_execute(arguments, timeout))


def require_success(result: Result, command: str) -> None:
    """Reject failed clients without echoing potentially sensitive diagnostics.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    if result.returncode:
        msg = f"{command} failed with exit {result.returncode}"
        raise ReleaseAssetError(msg)


def download_pypi_file(file: PypiFile, destination: Path) -> None:
    """Fetch and verify a canonical file before staging it for GitHub.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    result = run_command(
        [*PYPI_DOWNLOAD_CURL_ARGUMENTS, str(destination), file.url], timeout=330
    )
    require_success(result, "curl PyPI file download")
    if sha256_file(destination) != file.sha256:
        msg = f"{destination.name} download digest mismatch"
        raise ReleaseAssetError(msg)
