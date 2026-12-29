"""Run bounded release clients through the command allowlist.

`run_command` and `require_success` provide the gh and curl boundary used by
`release_assets_cli` and `release_recovery`. `download_pypi_file` uses the
fixed HTTPS arguments from `release_curl`, then checks bytes with
`release_assets.sha256_file`. Client execution and downloads are effects;
command labels and deadlines keep their diagnostics bounded.
"""

import asyncio
import typing as typ

from cuprum import Program, ProgramCatalogue, ProjectSettings, sh

from scripts.release_assets import ReleaseAssetError
from scripts.release_curl import PYPI_DOWNLOAD_CURL_ARGUMENTS
from scripts.release_files import sha256_file

if typ.TYPE_CHECKING:
    import collections.abc as cabc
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
    """Captured process output, normalized for the Buildlimits release driver.

    Examples
    --------
    >>> Result(0, "version 1.0", "").returncode
    0
    """

    returncode: int
    stdout: str
    stderr: str


async def _execute(arguments: list[str], deadline: float) -> Result:
    """Bound even a stalled client, for example a blocked GitHub API read.

    Returns
    -------
    Result

    Raises
    ------
    ReleaseAssetError
        If the client fails to complete within its command budget.
    """
    command = sh.make(Program(arguments[0]), catalogue=_CATALOGUE)
    try:
        async with asyncio.timeout(deadline):
            result = await command(*arguments[1:]).run()
    except TimeoutError as error:
        # Only the allowlisted program name is safe to echo. Arguments may
        # contain credentials or server-provided URLs.
        message = f"{arguments[0]} client timed out after {deadline:g} s"
        raise ReleaseAssetError(message) from error
    return Result(result.exit_code, result.stdout or "", result.stderr or "")


def run_command(arguments: list[str], *, timeout: float = 150) -> Result:
    """Run an allowlisted client, for example ``gh --version``.

    Returns
    -------
    Result

    Examples
    --------
    >>> result = run_command(["gh", "--version"])
    >>> result.returncode == 0
    True
    """
    return asyncio.run(_execute(arguments, timeout))


def require_success(result: Result, command: str) -> None:
    """Reject failed clients without echoing potentially sensitive diagnostics.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.

    Examples
    --------
    >>> require_success(Result(0, "", ""), "gh release view")
    >>> print("GitHub release metadata is available")
    GitHub release metadata is available
    """
    if result.returncode:
        msg = f"{command} failed with exit {result.returncode}"
        raise ReleaseAssetError(msg)


def download_pypi_file(
    file: PypiFile,
    destination: Path,
    *,
    runner: cabc.Callable[..., Result] | None = None,
) -> None:
    """Fetch and verify a canonical file before staging it for GitHub.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.

    Examples
    --------
    >>> from pathlib import Path
    >>> from scripts.release_assets import PypiFile
    >>> from tempfile import TemporaryDirectory
    >>> from unittest.mock import Mock
    >>> with TemporaryDirectory() as root:
    ...     destination = Path(root) / "pkg.whl"
    ...     _ = destination.write_bytes(b"wheel")
    ...     entry = PypiFile(sha256_file(destination), "https://example.org/pkg.whl")
    ...     runner = Mock(return_value=Result(0, "", ""))
    ...     download_pypi_file(entry, destination, runner=runner)
    ...     destination.read_bytes()
    b'wheel'
    """
    runner = run_command if runner is None else runner
    result = runner(
        [*PYPI_DOWNLOAD_CURL_ARGUMENTS, str(destination), file.url], timeout=330
    )
    require_success(result, "curl PyPI file download")
    if sha256_file(destination) != file.sha256:
        msg = f"{destination.name} download digest mismatch"
        raise ReleaseAssetError(msg)
