"""The host-test helpers keep ``RUSTUP_TOOLCHAIN`` in the environments they build.

On a host with no default toolchain the variable is all a rustup proxy has to
go on, so a helper that drops it makes ``cargo`` and ``rustc`` fail with "could
not choose a version". These tests need no real toolchain: they read the
environment each helper builds.
"""

import subprocess
import types
import typing as typ
from pathlib import Path

import rustc_query_host_checks
from rustc_query_host_support import cargo_environment
from test_rustc_query_timings import _clean_environment

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import pytest

TOOLCHAIN = "stable-test-triple"


def test_tool_version_keeps_the_toolchain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the version query under the host's toolchain choice."""
    seen: list[cabc.Mapping[str, str]] = []

    def fake_run(
        argv: list[str], *, env: cabc.Mapping[str, str], **_options: object
    ) -> subprocess.CompletedProcess[str]:
        """Record the environment the version query runs under."""
        seen.append(env)
        return subprocess.CompletedProcess(argv, 0, stdout="cargo 1.0\n", stderr="")

    monkeypatch.setenv("RUSTUP_TOOLCHAIN", TOOLCHAIN)
    monkeypatch.setattr(rustc_query_host_checks.subprocess, "run", fake_run)
    monkeypatch.setattr(
        rustc_query_host_checks.shutil, "which", lambda name: f"/stub/{name}"
    )

    assert rustc_query_host_checks.tool_version(["cargo", "--version"], "Cargo"), (
        "the stubbed version query returns its output"
    )
    assert seen[0].get("RUSTUP_TOOLCHAIN") == TOOLCHAIN, (
        "the version query must run under the host's toolchain choice"
    )


def test_timing_probe_environment_keeps_the_toolchain() -> None:
    """Keep the toolchain while dropping compiler overrides."""
    cleaned = _clean_environment({
        "RUSTUP_TOOLCHAIN": TOOLCHAIN,
        "RUSTC_WRAPPER": "/stub/wrapper",
    })

    assert cleaned.get("RUSTUP_TOOLCHAIN") == TOOLCHAIN, "the toolchain must stay"
    assert "RUSTC_WRAPPER" not in cleaned, "compiler overrides are still dropped"


def test_cargo_environment_keeps_the_toolchain(tmp_path: Path) -> None:
    """Keep the toolchain in the private Cargo environment."""
    harness = types.SimpleNamespace(
        env={"RUSTUP_TOOLCHAIN": TOOLCHAIN, "RUSTFLAGS": "-Dwarnings"},
        work=tmp_path,
    )

    environment = cargo_environment(typ.cast("typ.Any", harness), tmp_path / "wrapper")

    assert environment.get("RUSTUP_TOOLCHAIN") == TOOLCHAIN, "the toolchain must stay"
    assert "RUSTFLAGS" not in environment, "compiler overrides are still dropped"
