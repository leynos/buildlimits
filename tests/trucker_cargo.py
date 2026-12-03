"""The offline Cargo fixture for the real-Trucker acceptance checks.

The fixture is one binary crate with no dependencies, so every build can run
``--offline``. Trucker treats an own crate as a worktree crate only when its
source lies under a repository, which is why this module creates a real git
repository and real ``git worktree`` checkouts. Sources are aged past Trucker's
one-second settling rule before a build, so a compile is stored rather than
passed through.

The helpers are separate from :mod:`trucker_host` so both modules stay inside
the project's file-length limit: that module owns the pinned binary and the
toolchain, and this one owns the Cargo fixture and the store log.
"""

import contextlib
import fcntl
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv, no shell.
import time
import typing as typ
from pathlib import Path

from harness_config import BackendSettings, TruckerSettings
from harness_processes import journal_records
from systemd_harness import Harness

from buildlimits import cache_paths

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_BUILD_TIMEOUT_SECONDS = 300.0

#: Git variables that redirect an operation to another repository. An
#: inherited value would make the fixture's commands edit the caller's index
#: or HEAD despite ``-C``, so the fixture environment clears them.
_GIT_LOCATION_VARIABLES = frozenset({
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_WORK_TREE",
})

#: The minimum fields in one Trucker log line: time, crate, milliseconds and
#: an outcome that may itself contain spaces.
_LOG_FIELDS = 4

#: Trucker refuses to store a compile whose source changed within the last
#: second. Aging a fixture past that rule is what makes a cold build a miss.
SETTLE_SECONDS = 1.2


def settle() -> None:
    """Age a fixture's sources past Trucker's one-second settling rule."""
    time.sleep(SETTLE_SECONDS)


@contextlib.contextmanager
def hold_collection(cache_home: Path) -> cabc.Generator[None]:
    """Hold Trucker's collection lock for the fixture's lifetime.

    Trucker starts a collection after every miss, and the collection evicts
    the least recently used entries while the store's filesystem is below its
    free-space floor. A host near full would then remove the entry this
    fixture expects to restore, so the check would report a cache miss that
    the cache never had the chance to serve. Trucker's own trigger leaves the
    store to a run that already holds the lock, which is what this holds.

    Parameters
    ----------
    cache_home : Path
        The fixture's private XDG cache home.

    Yields
    ------
    None
        While the collection lock is held.
    """
    # ``trucker`` appends its own directory to the XDG cache home.
    store = cache_home / "trucker"
    store.mkdir(parents=True, exist_ok=True)
    with (store / "gc.lock").open("a", encoding="ascii") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def start_trucker_harness(
    tmp_path: Path, trucker: str, cache_home: Path
) -> tuple[Harness, Path]:
    """Start a supervisor composing builds with the pinned Trucker client.

    Parameters
    ----------
    tmp_path : Path
        The test's private directory.
    trucker : str
        The pinned Trucker executable.
    cache_home : Path
        The cache home to pin into every group.

    Returns
    -------
    tuple[Harness, Path]
        The started harness and a private Cargo home. The caller owns the
        harness and must close it.
    """
    cache_home.mkdir(parents=True, exist_ok=True)
    harness = Harness(
        1,
        backend=BackendSettings(
            trucker=TruckerSettings(
                enabled=True, executable=trucker, cache_home=cache_home
            )
        ),
    )
    try:
        harness.start()
    except BaseException:
        harness.close()
        raise
    cargo_home = tmp_path / "cargo-home"
    cargo_home.mkdir()
    return harness, cargo_home


def make_repository(root: Path) -> Path:
    """Write a one-crate git repository with no dependencies.

    Parameters
    ----------
    root : Path
        The directory to create the repository under.

    Returns
    -------
    Path
        The repository root.
    """
    repository = root / "repo"
    (repository / "src").mkdir(parents=True)
    (repository / "Cargo.toml").write_text(
        '[package]\nname = "fixture"\nversion = "0.1.0"\nedition = "2021"\n\n'
        '[[bin]]\nname = "fixture"\npath = "src/main.rs"\n',
        encoding="utf-8",
    )
    (repository / "src" / "main.rs").write_text(_source("1"), encoding="utf-8")
    _git(repository, "init", "-q")
    _git(repository, "add", ".")
    _git(
        repository,
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "user.name=fixture",
        "commit",
        "--no-gpg-sign",
        "-qm",
        "initial",
    )
    return repository


def _source(value: str) -> str:
    """Return the binary crate's source for one printed value.

    Returns
    -------
    str
        A complete ``main.rs`` that prints ``value``.
    """
    return (
        f"fn value() -> u32 {{ {value} }}\n\n"
        'fn main() {\n    println!("{}", value());\n}\n'
    )


def _git_environment() -> dict[str, str]:
    """Return the environment a fixture git command runs with.

    Returns
    -------
    dict[str, str]
        The inherited environment without the variables that would redirect
        the command to another repository.
    """
    return cache_paths.environment_without(os.environ, _GIT_LOCATION_VARIABLES)


def _git(repository: Path, *arguments: str) -> None:
    """Run one fixed git command in a fixture repository."""
    subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        ["/usr/bin/git", "-C", str(repository), *arguments],
        check=True,
        capture_output=True,
        text=True,
        timeout=_BUILD_TIMEOUT_SECONDS,
        env=_git_environment(),
    )


def add_worktree(repository: Path, worktree: Path) -> None:
    """Create a real git worktree of the repository's current commit."""
    _git(repository, "worktree", "add", "-q", str(worktree), "HEAD")


def set_value(repository: Path, value: str) -> None:
    """Rewrite the crate's source to print ``value``.

    Parameters
    ----------
    repository : Path
        The checkout or worktree holding the crate.
    value : str
        The literal the crate's ``value`` function returns.
    """
    (repository / "src" / "main.rs").write_text(_source(value), encoding="utf-8")


def cargo_environment(
    harness: Harness, rustc: str, cargo: str, cargo_home: Path
) -> dict[str, str]:
    """Build the environment a Cargo build reaches the supervisor with.

    Parameters
    ----------
    harness : Harness
        The started harness, providing its adapter and supervisor environment.
    rustc : str
        The compiler Cargo should invoke.
    cargo : str
        The Cargo executable.
    cargo_home : Path
        A private Cargo home, so the fixture shares no registry state.

    Returns
    -------
    dict[str, str]
        The environment, including the adapter as ``RUSTC_WRAPPER``.
    """
    env = dict(harness.env)
    # A host-exported target, wrapper or build-flag setting must not change the
    # fixture's layout or make the compiler reject its own invocation.
    for key in (
        "CARGO_BUILD_RUSTFLAGS",
        "CARGO_BUILD_TARGET",
        "CARGO_ENCODED_RUSTFLAGS",
        "CARGO_TARGET_DIR",
        "RUSTFLAGS",
    ):
        env.pop(key, None)
    env.update({
        "RUSTC": rustc,
        "CARGO_HOME": str(cargo_home),
        "RUSTC_WRAPPER": str(harness.adapter),
        "CARGO_BUILD_RUSTC_WRAPPER": str(harness.adapter),
        "RUSTC_WORKSPACE_WRAPPER": "",
        "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER": "",
        "PATH": os.pathsep.join((
            str(Path(rustc).parent),
            str(Path(cargo).parent),
            "/usr/bin:/bin",
        )),
    })
    return env


def build_offline(cargo: str, directory: Path, env: cabc.Mapping[str, str]) -> None:
    """Run an offline Cargo build and require success.

    Raises
    ------
    AssertionError
        If the build fails; the message is Cargo's standard error.
    """
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        [cargo, "build", "--offline", "--target-dir", str(directory / "target")],
        cwd=directory,
        env=dict(env),
        check=False,
        capture_output=True,
        text=True,
        timeout=_BUILD_TIMEOUT_SECONDS,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr)


def run_fixture(directory: Path, env: cabc.Mapping[str, str]) -> str:
    """Run the freshly built binary and return what it printed.

    Returns
    -------
    str
        The binary's standard output, without the trailing newline.
    """
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        [str(directory / "target" / "debug" / "fixture")],
        env=dict(env),
        check=True,
        capture_output=True,
        text=True,
        timeout=_BUILD_TIMEOUT_SECONDS,
    )
    return completed.stdout.strip()


def store_log(cache_home: Path) -> str:
    """Read Trucker's own record of each invocation.

    Returns
    -------
    str
        The log text, or an empty string before the first invocation.
    """
    path = cache_home / "trucker" / "log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def fixture_outcomes(log: str) -> list[str]:
    """Read Trucker's outcome for each fixture compile, in order.

    Returns
    -------
    list[str]
        One outcome per fixture invocation, such as ``miss`` or ``hit``.
    """
    outcomes = []
    for line in log.splitlines():
        fields = line.split()
        if len(fields) >= _LOG_FIELDS and fields[1] == "fixture":
            outcomes.append(" ".join(fields[3:]))
    return outcomes


def admission_metrics(harness: Harness) -> list[dict[str, object]]:
    """Read the supervisor's own admission records for this harness.

    Returns
    -------
    list[dict[str, object]]
        Every ``request_admitted`` record, in journal order.
    """
    return [
        record
        for record in journal_records(harness.unit)
        if record.get("BUILD_LIMITS_SOURCE") == "supervisor"
        and record.get("BUILD_LIMITS_EVENT") == "request_admitted"
    ]
