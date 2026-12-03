"""Opt-in Clippy chain check through the pinned Trucker release.

Trucker probes the compiler it is given with ``-vV`` and caches the compile
that follows. A Cargo workspace wrapper changes that compiler to
``clippy-driver``, so this check runs the supported chain end to end through
``build-limits-rustc`` and the supervisor:

- a cold ``cargo check`` with Clippy's workspace wrapper stores a miss and
  still prints the lint diagnostic;
- the warm compile is restored from the store and replays that diagnostic;
- a denied lint fails the compile, and Trucker reports the failure rather than
  the check retrying it.

The fixture is one binary crate with no dependencies, so every build runs
``--offline``.
"""

import shutil
import subprocess
from pathlib import Path

import pytest
from harness_units import systemd_user_marks
from trucker_cargo import (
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

#: Clippy's diagnostic for the lint the fixture deliberately triggers.
_LINT = "needless_return"

_BUILD_TIMEOUT_SECONDS = 300.0


def _source(level: str) -> str:
    """Return the fixture's source at one Clippy lint level."""
    return (
        f"#![{level}(clippy::{_LINT})]\n\n"
        "fn value() -> u32 { return 1; }\n\n"
        'fn main() {\n    println!("{}", value());\n}\n'
    )


def _clippy_environment(environment: dict[str, str], driver: str) -> dict[str, str]:
    """Return a Cargo environment whose workspace wrapper is Clippy."""
    clippy = dict(environment)
    clippy["RUSTC_WORKSPACE_WRAPPER"] = driver
    # The inherited empty build setting would override the wrapper above.
    clippy.pop("CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER", None)
    return clippy


def _check(
    cargo: str, repository: Path, environment: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run one offline Cargo check and return its completed result."""
    return subprocess.run(
        [
            cargo,
            "check",
            "--offline",
            "--target-dir",
            str(repository / "target"),
        ],
        cwd=repository,
        env=dict(environment),
        check=False,
        capture_output=True,
        text=True,
        timeout=_BUILD_TIMEOUT_SECONDS,
    )


def test_a_clippy_chain_is_cached_and_its_lint_survives_a_hit(
    tmp_path: Path,
) -> None:
    """A warm Clippy compile restores the crate and replays its diagnostic."""
    rustc, cargo = require_supported_toolchain()
    trucker = trucker_binary()
    driver = shutil.which("clippy-driver")
    if driver is None:
        pytest.skip("clippy-driver is not installed")
    repository = make_repository(tmp_path)
    (repository / "src" / "main.rs").write_text(_source("warn"), encoding="utf-8")
    settle()
    cache_home = tmp_path / "cache"
    harness, cargo_home = start_trucker_harness(tmp_path, trucker, cache_home)
    try:
        environment = _clippy_environment(
            cargo_environment(harness, rustc, cargo, cargo_home), driver
        )

        cold = _check(cargo, repository, environment)
        assert cold.returncode == 0, cold.stderr
        assert _LINT in cold.stderr, cold.stderr
        outcomes = fixture_outcomes(store_log(cache_home))
        assert outcomes and outcomes[-1].startswith("miss"), outcomes

        # Cargo skips a fresh crate, so rewrite the same content: its mtime
        # changes while Trucker's content key does not, forcing a hit.
        (repository / "src" / "main.rs").write_text(_source("warn"), encoding="utf-8")
        settle()
        warm = _check(cargo, repository, environment)
        assert warm.returncode == 0, warm.stderr
        assert _LINT in warm.stderr, warm.stderr
        outcomes = fixture_outcomes(store_log(cache_home))
        assert "hit" in outcomes, outcomes

        (repository / "src" / "main.rs").write_text(_source("deny"), encoding="utf-8")
        settle()
        before = len(outcomes)
        denied = _check(cargo, repository, environment)
        assert denied.returncode != 0, denied.stderr
        assert _LINT in denied.stderr, denied.stderr
        outcomes = fixture_outcomes(store_log(cache_home))
        assert len(outcomes) == before + 1, (
            f"the denied lint must compile once: {outcomes}"
        )
        assert outcomes[-1].startswith("passthrough"), outcomes

        admitted = admission_metrics(harness)
        assert admitted, "the Clippy compiles must pass through admission"
        assert all(
            record.get("BUILD_LIMITS_CACHE_BACKEND") == "trucker" for record in admitted
        ), admitted
    finally:
        harness.close()
