"""Opt-in Dylint chain check through the pinned Trucker release.

Dylint runs ``cargo check`` with its driver as the workspace wrapper. This
check runs that chain through ``build-limits-rustc``, Trucker and the
supervisor against a caller-supplied prebuilt lint library. The fixture is a
real git repository and a fresh worktree, so Trucker can attempt a key; its
driver reads an unkeyed input, so Trucker correctly passes every compile
through uncached. The check requires one admitted uncached invocation per run,
the lint diagnostics, a changed lint configuration and the denied-lint failure
to match a direct build.

The library and its matching driver are host prerequisites, as they are for the
existing Dylint host acceptance; the check skips without them.
"""

import dataclasses as dc
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from harness_units import systemd_user_marks
from rustc_query_host_support import caller_dylint_library
from trucker_cargo import (
    add_worktree,
    admission_metrics,
    cargo_environment,
    fixture_outcomes,
    make_repository,
    set_value,
    settle,
    start_trucker_harness,
    store_log,
)
from trucker_host import (
    require_supported_toolchain,
    trucker_binary,
    trucker_host_marks,
)

pytestmark = [
    *trucker_host_marks(),
    *systemd_user_marks("needs a systemd user manager and busctl"),
    pytest.mark.timeout(900),
]

_DYLINT_TIMEOUT_SECONDS = 600.0

#: Variables that compose a wrapper. The direct oracle removes all of them.
_WRAPPER_VARIABLES = (
    "RUSTC_WRAPPER",
    "RUSTC_WORKSPACE_WRAPPER",
    "CARGO_BUILD_RUSTC_WRAPPER",
    "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER",
)


def _library_name(library: Path) -> str:
    """Return the Dylint library name Cargo's ``--lib`` option expects."""
    return library.stem.removeprefix("lib").split("@", 1)[0]


def _direct_environment(environment: dict[str, str]) -> dict[str, str]:
    """Return a Cargo environment that composes no cache wrapper."""
    direct = dict(environment)
    direct.update(dict.fromkeys(_WRAPPER_VARIABLES, ""))
    return direct


@dc.dataclass(frozen=True, slots=True)
class _Dylint:
    """One configured Dylint run against a fixture crate."""

    cargo: str
    directory: Path
    name: str
    environment: dict[str, str]

    def check(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        """Run one Dylint check, with extra Cargo check arguments."""
        return subprocess.run(
            [
                self.cargo,
                "dylint",
                "--lib",
                self.name,
                "--manifest-path",
                str(self.directory / "Cargo.toml"),
                "--",
                "--offline",
                *arguments,
            ],
            cwd=self.directory,
            env=dict(self.environment),
            check=False,
            capture_output=True,
            text=True,
            timeout=_DYLINT_TIMEOUT_SECONDS,
        )


def _assert_lint(result: subprocess.CompletedProcess[str], name: str) -> None:
    """Require a successful Dylint run that reported the lint."""
    assert result.returncode == 0, result.stderr
    assert name in result.stderr, result.stderr


def _warnings(stderr: str) -> int:
    """Count the warning lines one Dylint run printed."""
    return sum(line.startswith("warning: ") for line in stderr.splitlines())


def _outcomes(cache_home: Path) -> list[str]:
    """Read the fixture's Trucker outcomes."""
    return fixture_outcomes(store_log(cache_home))


def _uncached_run(
    dylint: _Dylint,
    cache_home: Path,
    label: str,
    *arguments: str,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run one Dylint check that must add one admitted uncached outcome."""
    before = len(_outcomes(cache_home))
    result = dylint.check(*arguments)
    outcomes = _outcomes(cache_home)
    assert len(outcomes) == before + 1, (
        f"{label}: the run must add one Trucker invocation: {outcomes}"
    )
    assert outcomes[-1].startswith("passthrough"), (
        f"{label}: expected an admitted uncached path: {outcomes[-1]}"
    )
    return result, outcomes


def _cached_runs(
    dylint: _Dylint,
    fresh: Path,
    cache_home: Path,
) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str]]:
    """Run the cold, warm, fresh, suppressed and denied cached checks."""
    cold, _ = _uncached_run(dylint, cache_home, "cold")
    _assert_lint(cold, dylint.name)

    set_value(dylint.directory, "2")
    settle()
    warm, _ = _uncached_run(dylint, cache_home, "warm")
    _assert_lint(warm, dylint.name)

    add_worktree(dylint.directory, fresh)
    settle()
    fresh_dylint = _Dylint(dylint.cargo, fresh, dylint.name, dylint.environment)
    fresh_run, _ = _uncached_run(fresh_dylint, cache_home, "fresh worktree")
    _assert_lint(fresh_run, dylint.name)

    suppressed = dict(dylint.environment)
    suppressed["DYLINT_RUSTFLAGS"] = f"-A {dylint.name}"
    set_value(dylint.directory, "3")
    settle()
    quiet = _Dylint(dylint.cargo, dylint.directory, dylint.name, suppressed)
    quiet_run, _ = _uncached_run(quiet, cache_home, "suppressed")
    assert quiet_run.returncode == 0, quiet_run.stderr
    assert dylint.name not in quiet_run.stderr, quiet_run.stderr

    denied_env = dict(dylint.environment)
    denied_env["DYLINT_RUSTFLAGS"] = "-D warnings"
    set_value(dylint.directory, "4")
    settle()
    denied_dylint = _Dylint(dylint.cargo, dylint.directory, dylint.name, denied_env)
    denied, _ = _uncached_run(denied_dylint, cache_home, "denied")
    assert denied.returncode != 0, denied.stderr
    assert dylint.name in denied.stderr, denied.stderr
    return fresh_run, denied


def _direct_oracle(
    direct: _Dylint,
    fresh_run: subprocess.CompletedProcess[str],
    denied: subprocess.CompletedProcess[str],
) -> None:
    """Require a direct build to agree with the cached diagnostics."""
    direct_cold = direct.check()
    assert direct_cold.returncode == 0, direct_cold.stderr
    assert direct.name in direct_cold.stderr, direct_cold.stderr
    assert _warnings(direct_cold.stderr) == _warnings(fresh_run.stderr), (
        "the cached and direct diagnostics must agree"
    )

    set_value(direct.directory, "5")
    settle()
    denied_env = dict(direct.environment)
    denied_env["DYLINT_RUSTFLAGS"] = "-D warnings"
    direct_denied = _Dylint(
        direct.cargo, direct.directory, direct.name, denied_env
    ).check()
    assert direct_denied.returncode == denied.returncode != 0, direct_denied.stderr
    assert direct.name in direct_denied.stderr, direct_denied.stderr
    assert _warnings(direct_denied.stderr) == _warnings(denied.stderr), (
        "the cached and direct denied diagnostics must agree"
    )


def test_dylint_uses_the_admitted_uncached_path_and_keeps_its_lints(
    tmp_path: Path,
) -> None:
    """Every Dylint run adds an admitted uncached compile and keeps its lint."""
    if shutil.which("cargo-dylint") is None:
        pytest.skip("cargo-dylint is not installed")
    clippy_repo = os.environ.get("DYLINT_CLIPPY_REPO")
    if not clippy_repo:
        pytest.skip("DYLINT_CLIPPY_REPO is unset")
    library_path, library = caller_dylint_library()
    name = _library_name(library)
    rustc, cargo = require_supported_toolchain()
    trucker = trucker_binary()
    repository = make_repository(tmp_path)
    fresh = tmp_path / "fresh"
    cache_home = tmp_path / "cache"
    harness, cargo_home = start_trucker_harness(tmp_path, trucker, cache_home)
    try:
        environment = cargo_environment(harness, rustc, cargo, cargo_home)
        environment["DYLINT_LIBRARY_PATH"] = library_path
        environment["DYLINT_CLIPPY_REPO"] = clippy_repo
        environment["CARGO_NET_OFFLINE"] = "true"
        environment["PATH"] = os.pathsep.join((
            str(Path(shutil.which("cargo-dylint") or "").parent),
            environment["PATH"],
        ))
        fresh_run, denied = _cached_runs(
            _Dylint(cargo, repository, name, environment), fresh, cache_home
        )
        _direct_oracle(
            _Dylint(cargo, fresh, name, _direct_environment(environment)),
            fresh_run,
            denied,
        )

        outcomes = _outcomes(cache_home)
        assert outcomes.count("passthrough unkeyed-input") == 4, outcomes
        assert outcomes[-1] == "passthrough rustc-failed", outcomes
        admitted = admission_metrics(harness)
        assert admitted, "the Dylint compiles must pass through admission"
        assert all(
            record.get("BUILD_LIMITS_CACHE_BACKEND") == "trucker" for record in admitted
        ), admitted
    finally:
        harness.close()
