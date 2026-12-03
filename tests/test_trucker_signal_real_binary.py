"""Opt-in supervisor-path check for a signalled compiler under Trucker.

The direct-scope test pins what the pinned Trucker release does with a
signalled compiler. This check pins what the supervisor returns to the build:
Cargo invokes the admitted adapter, Trucker runs the signalling compiler once,
the group fails, and the token comes back. buildlimits must not retry the
compilation or report success.
"""

import subprocess
from pathlib import Path

import pytest
from harness_units import systemd_user_marks
from systemd_harness import wait_for
from trucker_cargo import (
    admission_metrics,
    cargo_environment,
    make_repository,
    settle,
    start_trucker_harness,
)
from trucker_host import (
    require_supported_toolchain,
    trucker_binary,
    trucker_host_marks,
)
from trucker_probe import write_signalling_compiler

pytestmark = [
    *trucker_host_marks(),
    *systemd_user_marks("needs a systemd user manager and busctl"),
    pytest.mark.timeout(900),
]

_BUILD_TIMEOUT_SECONDS = 300.0

_SOURCE = 'fn main() {\n    println!("1");\n}\n'


def test_a_signalled_compiler_fails_the_admitted_build_once(
    tmp_path: Path,
) -> None:
    """The supervisor returns the failure and does not retry the compiler."""
    rustc, cargo = require_supported_toolchain()
    trucker = trucker_binary()
    repository = make_repository(tmp_path)
    (repository / "src" / "main.rs").write_text(_SOURCE, encoding="utf-8")
    settle()
    probe = tmp_path / "probe"
    probe.mkdir()
    compiler = write_signalling_compiler(tmp_path / "signalling-rustc", rustc, probe)
    cache_home = tmp_path / "cache"
    harness, cargo_home = start_trucker_harness(tmp_path, trucker, cache_home)
    try:
        environment = cargo_environment(harness, rustc, cargo, cargo_home)
        environment["RUSTC"] = str(compiler)

        completed = subprocess.run(
            [
                cargo,
                "build",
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

        assert completed.returncode != 0, completed.stderr
        invocations = (probe / "invocations").read_text(encoding="ascii").splitlines()
        assert invocations == ["invoked"], (
            f"the admitted build must run the compiler once: {invocations}"
        )
        admitted = admission_metrics(harness)
        assert admitted, "the failed build must still pass through admission"
        assert all(
            record.get("BUILD_LIMITS_CACHE_BACKEND") == "trucker" for record in admitted
        ), admitted
        assert wait_for(lambda: harness.status()["held"] == 0), harness.journal()
        finished = [
            line
            for line in harness.journal().splitlines()
            if "finished request" in line
        ]
        assert finished, harness.journal()
        assert "code=1" in finished[-1], finished[-1]
        assert "signal=None" in finished[-1], finished[-1]
    finally:
        harness.close()
