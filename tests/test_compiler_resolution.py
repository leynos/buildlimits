"""The adapter resolves a rustup proxy to its concrete compiler (ADR 014 D2)."""

import functools
import os
import subprocess
import typing as typ
from pathlib import Path

import pytest
from outcome_test_helpers import outcome_module

# Loaded lazily by name, as the other outcome tests do.
_resolution = functools.partial(outcome_module, "compiler_resolution")


def _toolchain(root: Path, name: str) -> Path:
    """Create a fake toolchain with a concrete ``rustc`` and return its root."""
    toolchain = root / "toolchains" / name
    (toolchain / "bin").mkdir(parents=True)
    compiler = toolchain / "bin" / "rustc"
    compiler.write_text("#!/bin/sh\n", encoding="utf-8")
    compiler.chmod(0o755)
    return toolchain


def _proxy(root: Path) -> Path:
    """Create a fake rustup and a ``rustc`` proxy that is a link to it."""
    bin_dir = root / "cargo" / "bin"
    bin_dir.mkdir(parents=True)
    rustup = bin_dir / "rustup"
    rustup.write_text("#!/bin/sh\n", encoding="utf-8")
    rustup.chmod(0o755)
    proxy = bin_dir / "rustc"
    proxy.symlink_to(rustup)
    return proxy


class _Runner:
    """A recording stand-in for the process runner."""

    def __init__(self, stdout: str = "", returncode: int = 0) -> None:
        """Remember the canned answer and start with no calls."""
        self.stdout = stdout
        self.returncode = returncode
        self.calls: list[tuple[list[str], dict[str, typ.Any]]] = []

    def __call__(
        self,
        command: list[str],
        **options: typ.Any,  # ruff: ignore[any-type] - mirrors subprocess.run.
    ) -> subprocess.CompletedProcess[str]:
        """Record the call and answer it."""
        self.calls.append((command, options))
        return subprocess.CompletedProcess(
            command, self.returncode, stdout=self.stdout, stderr=""
        )


def test_a_concrete_compiler_is_returned_without_running_anything(
    tmp_path: Path,
) -> None:
    """Only a proxy pays for a resolution."""
    toolchain = _toolchain(tmp_path, "stable")
    runner = _Runner()
    compiler = str(toolchain / "bin" / "rustc")

    found = _resolution().concrete_compiler(
        (compiler, "--crate-name", "x"), {}, str(tmp_path), run=runner
    )

    assert found == compiler, "an absolute concrete compiler is already resolved"
    assert not runner.calls, "no process was started"


def test_a_proxy_resolves_through_its_own_sysroot_query(tmp_path: Path) -> None:
    """The proxy chooses the toolchain; the adapter only asks which."""
    toolchain = _toolchain(tmp_path, "stable")
    proxy = _proxy(tmp_path)
    runner = _Runner(stdout=f"{toolchain}\n")
    env = {"PATH": "/usr/bin", "RUSTUP_TOOLCHAIN": "stable"}

    found = _resolution().concrete_compiler(
        (str(proxy), "--crate-name", "x"), env, str(tmp_path), run=runner
    )

    assert found == str(toolchain / "bin" / "rustc"), "the sysroot's own rustc"
    ((command, options),) = runner.calls
    assert command == [str(proxy), "--print", "sysroot"], command
    assert options["env"] == env, "rustup sees the request's own environment"
    assert options["cwd"] == str(tmp_path), "and its directory, for toolchain files"


@pytest.mark.parametrize(
    ("stdout", "returncode"),
    [("", 0), ("/no/such/sysroot\n", 0), ("junk", 1)],
)
def test_a_failed_resolution_yields_no_compiler(
    stdout: str, returncode: int, tmp_path: Path
) -> None:
    """A failure never falls back to wrapping the proxy."""
    proxy = _proxy(tmp_path)

    found = _resolution().concrete_compiler(
        (str(proxy), "-vV"),
        {},
        str(tmp_path),
        run=_Runner(stdout=stdout, returncode=returncode),
    )

    assert found is None, "the request is left to the counter window"


def test_an_explicit_toolchain_argument_is_not_resolved(tmp_path: Path) -> None:
    """The adapter cannot hand the supervisor a consistent argv for ``+nightly``."""
    proxy = _proxy(tmp_path)
    runner = _Runner(stdout=f"{_toolchain(tmp_path, 'nightly')}\n")

    found = _resolution().concrete_compiler(
        (str(proxy), "+nightly", "-vV"), {}, str(tmp_path), run=runner
    )

    assert found is None, "left to the fallback with a closed reason"
    assert not runner.calls, "and nothing was run"


def test_a_bare_name_is_looked_up_on_the_request_path(tmp_path: Path) -> None:
    """Cargo may hand the adapter ``rustc``; the request's PATH decides what it is."""
    toolchain = _toolchain(tmp_path, "stable")
    env = {"PATH": f"{toolchain / 'bin'}{os.pathsep}/usr/bin"}

    found = _resolution().concrete_compiler(
        ("rustc", "-vV"), env, str(tmp_path), run=_Runner()
    )

    assert found == str(toolchain / "bin" / "rustc"), "the concrete compiler on PATH"


def test_request_environment_names_the_compiler_for_the_supervisor(
    tmp_path: Path,
) -> None:
    """The answer travels in the request environment, leaving argv untouched."""
    toolchain = _toolchain(tmp_path, "stable")
    proxy = _proxy(tmp_path)

    env = _resolution().request_environment(
        (str(proxy), "-vV"),
        {"PATH": "/usr/bin"},
        str(tmp_path),
        run=_Runner(stdout=f"{toolchain}\n"),
    )

    assert env["BUILD_LIMITS_COMPILER"] == str(toolchain / "bin" / "rustc"), env
    assert env["PATH"] == "/usr/bin", "the rest of the environment is unchanged"


def test_request_environment_drops_a_stale_caller_value(tmp_path: Path) -> None:
    """A caller cannot name the compiler the supervisor will wrap."""
    proxy = _proxy(tmp_path)

    env = _resolution().request_environment(
        (str(proxy), "-vV"),
        {"BUILD_LIMITS_COMPILER": "/evil/rustc"},
        str(tmp_path),
        run=_Runner(returncode=1),
    )

    assert "BUILD_LIMITS_COMPILER" not in env, "only the adapter's own answer is sent"


def test_resolving_a_proxy_keeps_rustups_loader_path_repair(tmp_path: Path) -> None:
    """The shim runs the concrete compiler, so its loader path must be repaired.

    The adapter's own repair inspects the proxy and leaves a poisoned
    ``LD_LIBRARY_PATH`` alone; rustup would prepend the toolchain's ``lib``.
    Bypassing the proxy must not drop that, or ``rustc`` cannot load its driver.
    """
    toolchain = _toolchain(tmp_path, "stable")
    (toolchain / "lib").mkdir()
    (toolchain / "lib" / "librustc_driver-abc.so").write_bytes(b"")
    proxy = _proxy(tmp_path)

    env = _resolution().request_environment(
        (str(proxy), "-vV"),
        {"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/poisoned"},
        str(tmp_path),
        run=_Runner(stdout=f"{toolchain}\n"),
    )

    assert env["LD_LIBRARY_PATH"] == f"{toolchain / 'lib'}:/poisoned", env
