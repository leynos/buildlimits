"""Opt-in Dylint chain check through the pinned Trucker release.

Dylint runs ``cargo check`` with its driver as the workspace wrapper. This
check runs that chain through ``build-limits-rustc``, Trucker and the
supervisor against a caller-supplied prebuilt lint library. The fixture is a
real git repository and a fresh worktree, so Trucker can attempt a key; its
driver reads an unkeyed input, so Trucker correctly passes every compile
through uncached. The check requires that admitted path, the lint diagnostics,
changed lint configuration and the denied-lint failure to match a direct build.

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


def test_dylint_uses_the_admitted_uncached_path_and_keeps_its_lints(
    tmp_path: Path,
) -> None:
    """Cold, warm, fresh-worktree, config and denied runs match direct."""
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
        dylint = _Dylint(cargo, repository, name, environment)

        _assert_lint(dylint.check(), name)
        settle()
        (repository / "src" / "main.rs").write_text(
            (repository / "src" / "main.rs").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        settle()
        _assert_lint(dylint.check(), name)

        add_worktree(repository, fresh)
        settle()
        _assert_lint(_Dylint(cargo, fresh, name, environment).check(), name)

        denied = dylint.check("-D", "warnings")
        assert denied.returncode != 0, denied.stderr
        assert name in denied.stderr, denied.stderr

        direct = _Dylint(cargo, fresh, name, _direct_environment(environment))
        _assert_lint(direct.check(), name)
        direct_denied = direct.check("-D", "warnings")
        assert direct_denied.returncode != 0, direct_denied.stderr
        assert name in direct_denied.stderr, direct_denied.stderr

        outcomes = fixture_outcomes(store_log(cache_home))
        assert outcomes, "the Dylint compiles must reach Trucker"
        assert all(outcome.startswith("passthrough") for outcome in outcomes), outcomes
        assert any("unkeyed-input" in outcome for outcome in outcomes), outcomes
        admitted = admission_metrics(harness)
        assert admitted, "the Dylint compiles must pass through admission"
        assert all(
            record.get("BUILD_LIMITS_CACHE_BACKEND") == "trucker" for record in admitted
        ), admitted
    finally:
        harness.close()
