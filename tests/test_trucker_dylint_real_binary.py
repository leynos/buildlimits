"""Opt-in Dylint chain check through the pinned Trucker release.

Dylint runs ``cargo check`` with its driver as the workspace wrapper. This
check runs that chain through ``build-limits-rustc``, Trucker and the
supervisor against a caller-supplied prebuilt lint library. The fixture is not
a git repository, so Trucker cannot establish a safe key and passes the
compile through uncached; the check requires the admitted execution, the lint
diagnostics and the failure behaviour to survive that path.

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
    admission_metrics,
    cargo_environment,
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

_SOURCE = 'fn value() -> u32 { 1 }\n\nfn main() {\n    println!("{}", value());\n}\n'


def _library_name(library: Path) -> str:
    """Return the Dylint library name Cargo's ``--lib`` option expects."""
    return library.stem.removeprefix("lib").split("@", 1)[0]


def _crate(root: Path) -> Path:
    """Write a dependency-free crate with a function the lint can visit."""
    (root / "src").mkdir(parents=True)
    (root / "Cargo.toml").write_text(
        '[package]\nname = "dylint_fixture"\nversion = "0.1.0"\nedition = "2021"\n\n'
        '[[bin]]\nname = "dylint_fixture"\npath = "src/main.rs"\n',
        encoding="utf-8",
    )
    (root / "src" / "main.rs").write_text(_SOURCE, encoding="utf-8")
    return root


@dc.dataclass(frozen=True, slots=True)
class _Dylint:
    """One configured Dylint run against the fixture crate."""

    cargo: str
    crate: Path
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
                str(self.crate / "Cargo.toml"),
                "--",
                "--offline",
                *arguments,
            ],
            cwd=self.crate,
            env=dict(self.environment),
            check=False,
            capture_output=True,
            text=True,
            timeout=_DYLINT_TIMEOUT_SECONDS,
        )


def test_dylint_runs_through_trucker_and_keeps_its_diagnostics(
    tmp_path: Path,
) -> None:
    """Cold, warm and changed compiles keep the lint; a denied lint fails."""
    if shutil.which("cargo-dylint") is None:
        pytest.skip("cargo-dylint is not installed")
    clippy_repo = os.environ.get("DYLINT_CLIPPY_REPO")
    if not clippy_repo:
        pytest.skip("DYLINT_CLIPPY_REPO is unset")
    library_path, library = caller_dylint_library()
    name = _library_name(library)
    rustc, cargo = require_supported_toolchain()
    trucker = trucker_binary()
    crate = _crate(tmp_path / "crate")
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

        dylint = _Dylint(cargo, crate, name, environment)
        cold = dylint.check()
        assert cold.returncode == 0, cold.stderr
        assert name in cold.stderr, cold.stderr

        settle()
        warm = dylint.check()
        assert warm.returncode == 0, warm.stderr
        assert name in warm.stderr, warm.stderr

        (crate / "src" / "main.rs").write_text(
            _SOURCE + "\nfn other() -> u32 { 2 }\n", encoding="utf-8"
        )
        settle()
        changed = dylint.check()
        assert changed.returncode == 0, changed.stderr
        assert name in changed.stderr, changed.stderr

        denied = dylint.check("-D", "warnings")
        assert denied.returncode != 0, denied.stderr
        assert name in denied.stderr, denied.stderr

        log = store_log(cache_home)
        assert "dylint_fixture" in log, log
        assert "passthrough" in log, log
        admitted = admission_metrics(harness)
        assert admitted, "the Dylint compiles must pass through admission"
        assert all(
            record.get("BUILD_LIMITS_CACHE_BACKEND") == "trucker" for record in admitted
        ), admitted
    finally:
        harness.close()
