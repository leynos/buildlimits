"""Support the opt-in real-Trucker acceptance checks.

The pinned Trucker release exposes no version command, so support is pinned by
the SHA-256 of the published Linux binary rather than by parsing an answer it
does not give. A locally built binary at the same revision is refused: the
check is evidence about a release other hosts install, not about whatever was
in a target directory.

The Cargo fixture writes a git repository with one binary crate and no
dependencies, so every build can run ``--offline``. Trucker treats an own crate
as a worktree crate only when its source lies under a repository, which is why
the fixture is a real git repository and a fresh checkout is a real
``git worktree``. Sources are aged past Trucker's one-second settling rule
before a build, so a compile is stored rather than passed through.
"""

import hashlib
import os
import platform
import re
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv, no shell.
import sys
import typing as typ
from pathlib import Path

import pytest

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: The published Linux binaries this check has been verified against. Trucker
#: 1.0.1 is the inspected revision; a release changes the hash, which makes
#: the operator revisit this table rather than silently testing a new binary.
SUPPORTED_TRUCKER_SHA256 = {
    "x86_64": "696957e54148cf518c599663fc68e665951a3341f0b97d486b7e81aebb66a397",
    "aarch64": "9c23647dac03d525cfdca351232d199ea74b18197ea9dd96f5ef02ce174638ef",
}

#: The smallest Rust and Cargo release Trucker caches. Older compilers run
#: untouched, so a cache test against one would prove nothing.
MINIMUM_RELEASE = (1, 100)

TRUCKER_VERSION = "1.0.1"

_OPT_IN = "BUILD_LIMITS_TRUCKER_HOST_CHECK"
_OPT_IN_REASON = "set BUILD_LIMITS_TRUCKER_HOST_CHECK=1 to run the host check"
_LINUX_REASON = "the Trucker host check is only supported on Linux"
_UNSUPPORTED_VERSION_REASON = (
    f"the host check requires the pinned Trucker {TRUCKER_VERSION} release"
)
_UNSUPPORTED_ARCH_REASON = "no pinned Trucker binary exists for this machine"
_MISSING_RUST_REASON = "the Trucker host check requires rustc and cargo 1.100 or later"
_VERSION_TIMEOUT_SECONDS = 10.0
_BUILD_TIMEOUT_SECONDS = 300.0

#: The minimum fields in one Trucker log line: time, crate, milliseconds and
#: an outcome that may itself contain spaces.
_LOG_FIELDS = 4

#: Trucker refuses to store a compile whose source changed within the last
#: second. Aging a fixture past that rule is what makes a cold build a miss.
SETTLE_SECONDS = 1.2


def trucker_host_marks() -> list[pytest.MarkDecorator]:
    """Mark an opt-in Linux check and skip hosts without the pinned binary.

    Returns
    -------
    list[pytest.MarkDecorator]
        The opt-in, platform and binary-identity marks.
    """
    marks = [pytest.mark.trucker_host_check, pytest.mark.timeout(900)]
    if sys.platform != "linux":
        marks.append(pytest.mark.skipif(condition=True, reason=_LINUX_REASON))
        return marks
    if os.environ.get(_OPT_IN) != "1":
        marks.append(pytest.mark.skipif(condition=True, reason=_OPT_IN_REASON))
        return marks
    executable = shutil.which("trucker")
    if executable is None:
        marks.append(
            pytest.mark.skipif(condition=True, reason="trucker is not installed")
        )
        return marks
    reason = _identity_refusal(executable)
    if reason:
        marks.append(pytest.mark.skipif(condition=True, reason=reason))
    return marks


def _identity_refusal(executable: str) -> str:
    """Return why a binary cannot run the pinned check, or an empty string.

    Returns
    -------
    str
        The skip reason, empty when the binary is the pinned release.
    """
    expected = SUPPORTED_TRUCKER_SHA256.get(platform.machine())
    if expected is None:
        return _UNSUPPORTED_ARCH_REASON
    digest = hashlib.sha256(Path(executable).read_bytes()).hexdigest()
    return "" if digest == expected else _UNSUPPORTED_VERSION_REASON


def trucker_binary() -> str:
    """Return the pinned Trucker executable the marks approved.

    Returns
    -------
    str
        The resolved binary path.

    Raises
    ------
    RuntimeError
        If no binary is installed; the module marks should have skipped first.
    """
    executable = shutil.which("trucker")
    if executable is None:
        message = "trucker_host_marks must check binary availability"
        raise RuntimeError(message)
    return executable


def _release(version_output: str) -> tuple[int, int] | None:
    """Read the major and minor release from ``rustc -vV`` output.

    Returns
    -------
    tuple[int, int] | None
        The release, or ``None`` when the output does not name one.
    """
    line = next(
        (line for line in version_output.splitlines() if line.startswith("release: ")),
        None,
    )
    if line is None:
        return None
    numbers = line.removeprefix("release: ").split(".")
    try:
        return int(numbers[0]), int(numbers[1].split("-")[0])
    except IndexError, ValueError:
        return None


def _cargo_release(version_output: str) -> tuple[int, int] | None:
    """Read the major and minor release from ``cargo --version`` output.

    Returns
    -------
    tuple[int, int] | None
        The release, or ``None`` when the output does not name one.
    """
    lines = version_output.splitlines()
    match = re.search(r"\b(\d+)\.(\d+)", lines[0]) if lines else None
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def _resolved_tool(name: str) -> str | None:
    """Resolve a Rust tool through rustup, or directly when rustup is absent.

    A check that runs with a private ``HOME`` cannot use the rustup proxy: the
    proxy looks for its toolchains under that home and finds none. Asking
    ``rustup which`` here, in the test's own environment, yields the real
    toolchain binary the private environment can execute.

    Returns
    -------
    str | None
        The resolved tool, or ``None`` when it is not installed.
    """
    rustup = shutil.which("rustup")
    if rustup is not None:
        completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
            [rustup, "which", name],
            check=False,
            capture_output=True,
            text=True,
            timeout=_VERSION_TIMEOUT_SECONDS,
        )
        if completed.returncode == 0 and completed.stdout.strip():
            return completed.stdout.strip()
    return shutil.which(name)


def _require_tool(name: str) -> str:
    """Return a required Rust tool, or skip the check.

    Returns
    -------
    str
        The resolved tool path.
    """
    tool = _resolved_tool(name)
    if tool is None:
        pytest.skip(_MISSING_RUST_REASON)
    return tool


def _require_release(
    tool: str,
    argument: str,
    read: cabc.Callable[[str], tuple[int, int] | None],
) -> None:
    """Skip unless the tool reports at least Trucker's minimum release."""
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        [tool, argument],
        check=False,
        capture_output=True,
        text=True,
        timeout=_VERSION_TIMEOUT_SECONDS,
    )
    release = read(completed.stdout)
    if completed.returncode != 0 or release is None:
        pytest.skip(_MISSING_RUST_REASON)
    if release < MINIMUM_RELEASE:
        pytest.skip(_MISSING_RUST_REASON)


def require_supported_toolchain() -> tuple[str, str]:
    """Return the rustc and cargo paths Trucker can cache with.

    Both tools must report at least Trucker's minimum release: Cargo caches
    through Trucker too, so a supported compiler paired with an older Cargo
    would not exercise the contract.

    Returns
    -------
    tuple[str, str]
        The compiler and Cargo executables. The caller is skipped when either
        is missing or predates Trucker's cache support.
    """
    rustc = _require_tool("rustc")
    cargo = _require_tool("cargo")
    _require_release(rustc, "-vV", _release)
    _require_release(cargo, "--version", _cargo_release)
    return rustc, cargo
