"""The adapter resolves a rustup proxy to its concrete compiler (ADR 014 D2)."""

import functools
import os
import subprocess
import typing as typ
from pathlib import Path

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from outcome_test_helpers import outcome_module

from buildlimits import adapter_proxy, proxy_notes
from buildlimits.timing import Clock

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

    found = _resolution().resolve_compiler_may_start_proxy(
        (compiler, "--crate-name", "x"), {}, str(tmp_path), run=runner
    )

    assert found == _resolution().Resolved(compiler), "already resolved"
    assert not runner.calls, "no process was started"


def test_a_relative_path_entry_is_searched_from_the_request_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bare name found through ``toolchain/bin`` is that request's own compiler."""
    request_dir = tmp_path / "work"
    toolchain = _toolchain(request_dir, "stable")
    relative_bin = str((toolchain / "bin").relative_to(request_dir))
    # The supervisor's own directory must not matter, or the lookup would be
    # answered from the wrong place.
    elsewhere = tmp_path / "supervisor"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    found = _resolution().resolve_compiler_may_start_proxy(
        ("rustc", "-vV"), {"PATH": f"{relative_bin}:/usr/bin"}, str(request_dir)
    )

    compiler = str(toolchain / "bin" / "rustc")
    assert found == _resolution().Resolved(compiler), "an absolute path, under cwd"


def test_a_proxy_resolves_through_its_own_sysroot_query(tmp_path: Path) -> None:
    """The proxy chooses the toolchain; the adapter only asks which."""
    toolchain = _toolchain(tmp_path, "stable")
    proxy = _proxy(tmp_path)
    runner = _Runner(stdout=f"{toolchain}\n")
    env = {"PATH": "/usr/bin", "RUSTUP_TOOLCHAIN": "stable"}

    found = _resolution().resolve_compiler_may_start_proxy(
        (str(proxy), "--crate-name", "x"), env, str(tmp_path), run=runner
    )

    resolved = _resolution().Resolved(str(toolchain / "bin" / "rustc"))
    assert found == resolved, "the sysroot's own rustc"
    ((command, options),) = runner.calls
    assert command == [str(proxy), "--print", "sysroot"], command
    assert options["env"] == env, "rustup sees the request's own environment"
    assert options["cwd"] == str(tmp_path), "and its directory, for toolchain files"


@pytest.mark.parametrize(
    ("stdout", "returncode", "reason"),
    [
        ("", 0, "proxy_unanswered"),
        ("junk", 1, "proxy_unanswered"),
        ("/no/such/sysroot\n", 0, "proxy_answer_unusable"),
    ],
)
def test_a_failed_resolution_names_why_it_failed(
    stdout: str, returncode: int, reason: str, tmp_path: Path
) -> None:
    """A failure never falls back to wrapping the proxy, and says which kind."""
    proxy = _proxy(tmp_path)

    found = _resolution().resolve_compiler_may_start_proxy(
        (str(proxy), "-vV"),
        {},
        str(tmp_path),
        run=_Runner(stdout=stdout, returncode=returncode),
    )

    assert found == _resolution().Unresolved(reason), "the request is left to a window"


def test_a_proxy_that_cannot_be_run_is_unanswered(tmp_path: Path) -> None:
    """A runner that fails to start is reported, not raised."""
    proxy = _proxy(tmp_path)

    def broken(*_args: object, **_kwargs: object) -> typ.NoReturn:
        """Fail as a runner does when the proxy cannot be started."""
        message = "no such file"
        raise FileNotFoundError(message)

    found = _resolution().resolve_compiler_may_start_proxy(
        (str(proxy), "-vV"), {}, str(tmp_path), run=broken
    )

    assert found == _resolution().Unresolved("proxy_unanswered"), found


def test_a_compiler_that_cannot_be_found_has_a_named_reason(tmp_path: Path) -> None:
    """No argv, or a name nothing on PATH answers to, is ``no_compiler``."""
    for argv in ((), ("no-such-rustc-anywhere", "-vV")):
        found = _resolution().resolve_compiler_may_start_proxy(
            argv, {"PATH": "/no/such"}, str(tmp_path), run=_Runner()
        )

        assert found == _resolution().Unresolved("no_compiler"), (argv, found)


def test_a_request_without_path_is_searched_on_the_default_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child with no ``PATH`` searches ``os.defpath``, not the adapter's own."""
    private = _toolchain(tmp_path / "adapter", "private")
    default = _toolchain(tmp_path / "default", "stable")
    monkeypatch.setenv("PATH", str(private / "bin"))
    monkeypatch.setattr(os, "defpath", str(default / "bin"))

    found = _resolution().resolve_compiler_may_start_proxy(
        ("rustc", "-vV"), {}, str(tmp_path), run=_Runner()
    )

    resolved = _resolution().Resolved(str(default / "bin" / "rustc"))
    assert found == resolved, "the adapter's private rustc must not be wrapped"


def test_an_explicitly_empty_path_still_finds_nothing_off_the_request_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an absent ``PATH`` falls back; an empty one keeps its meaning."""
    default = _toolchain(tmp_path / "default", "stable")
    monkeypatch.setattr(os, "defpath", str(default / "bin"))

    found = _resolution().resolve_compiler_may_start_proxy(
        ("rustc", "-vV"), {"PATH": ""}, str(tmp_path), run=_Runner()
    )

    assert found == _resolution().Unresolved("no_compiler"), found


def test_an_explicit_toolchain_argument_is_not_resolved(tmp_path: Path) -> None:
    """The adapter cannot hand the supervisor a consistent argv for ``+nightly``."""
    proxy = _proxy(tmp_path)
    runner = _Runner(stdout=f"{_toolchain(tmp_path, 'nightly')}\n")

    observed: list[int] = []
    runtime = _resolution().ResolutionRuntime(
        max_elapsed_ms=proxy_notes.MAX_PROXY_MS,
        run=runner,
        on_proxy_lookup=observed.append,
    )
    found = runtime.resolve_compiler((str(proxy), "+nightly", "-vV"), {}, str(tmp_path))

    assert found == _resolution().Unresolved("toolchain_argument"), "a named reason"
    assert not runner.calls, "and nothing was run"

    assert not observed, "an explicit toolchain never reports a proxy lookup"


def test_a_bare_name_is_looked_up_on_the_request_path(tmp_path: Path) -> None:
    """Cargo may hand the adapter ``rustc``; the request's PATH decides what it is."""
    toolchain = _toolchain(tmp_path, "stable")
    env = {"PATH": f"{toolchain / 'bin'}{os.pathsep}/usr/bin"}

    found = _resolution().resolve_compiler_may_start_proxy(
        ("rustc", "-vV"), env, str(tmp_path), run=_Runner()
    )

    resolved = _resolution().Resolved(str(toolchain / "bin" / "rustc"))
    assert found == resolved, "the concrete compiler on PATH"


def test_prepare_request_environment_names_the_compiler_for_the_supervisor(
    tmp_path: Path,
) -> None:
    """The answer travels in the request environment, leaving argv untouched."""
    toolchain = _toolchain(tmp_path, "stable")
    proxy = _proxy(tmp_path)

    env = adapter_proxy.prepare_request_environment(
        (str(proxy), "-vV"),
        {"PATH": "/usr/bin"},
        str(tmp_path),
        run=_Runner(stdout=f"{toolchain}\n"),
    )

    assert env["BUILD_LIMITS_COMPILER"] == str(toolchain / "bin" / "rustc"), env
    assert env["PATH"] == "/usr/bin", "the rest of the environment is unchanged"


def test_prepare_request_environment_drops_a_stale_caller_value(tmp_path: Path) -> None:
    """A caller cannot name the compiler the supervisor will wrap."""
    proxy = _proxy(tmp_path)

    env = adapter_proxy.prepare_request_environment(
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

    env = adapter_proxy.prepare_request_environment(
        (str(proxy), "-vV"),
        {"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/poisoned"},
        str(tmp_path),
        run=_Runner(stdout=f"{toolchain}\n"),
    )

    assert env["LD_LIBRARY_PATH"] == f"{toolchain / 'lib'}:/poisoned", env


def _deny_resolving(self: Path, *_args: object, **_kwargs: object) -> Path:
    """Fail as an unreadable directory would, for any path."""
    message = f"permission denied: {self.name}"
    raise PermissionError(message)


def test_a_compiler_the_file_system_cannot_inspect_is_not_taken_as_concrete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An I/O failure is a named reason, never an answer that it is no proxy."""
    toolchain = _toolchain(tmp_path, "stable")
    monkeypatch.setattr(Path, "resolve", _deny_resolving)

    found = _resolution().resolve_compiler_may_start_proxy(
        (str(toolchain / "bin" / "rustc"), "-vV"), {}, str(tmp_path), run=_Runner()
    )

    assert found == _resolution().Unresolved("proxy_check_failed"), found


def test_the_proxy_check_raises_for_io_trouble_but_not_for_a_missing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing at the path is a definite "no"; an unreadable path is an error."""
    shim = outcome_module("compiler_shim")
    assert shim.is_rustup_proxy(tmp_path / "missing" / "rustc") is False, "no file"

    monkeypatch.setattr(Path, "resolve", _deny_resolving)
    with pytest.raises(shim.ShimError) as raised:
        shim.is_rustup_proxy(tmp_path / "rustc")

    assert raised.value.reason == "proxy_check_failed", raised.value.reason


@pytest.mark.parametrize(
    ("runner", "reason"),
    [
        (_Runner(returncode=1), "proxy_unanswered"),
        (_Runner(stdout="/no/such/toolchain\n"), "proxy_answer_unusable"),
    ],
)
def test_an_unresolved_request_tells_the_supervisor_why(
    tmp_path: Path, runner: _Runner, reason: str
) -> None:
    """The closed reason travels with the request, so it can be counted."""
    proxy = _proxy(tmp_path)

    env = adapter_proxy.prepare_request_environment(
        (str(proxy), "-vV"),
        {"BUILD_LIMITS_COMPILER_UNRESOLVED": "caller's own note"},
        str(tmp_path),
        run=runner,
    )

    assert env["BUILD_LIMITS_COMPILER_UNRESOLVED"] == reason, env
    assert "BUILD_LIMITS_COMPILER" not in env, "and no compiler is named"


def test_a_resolved_request_carries_no_reason(tmp_path: Path) -> None:
    """Only a failure leaves a note, and a caller's own note never survives."""
    toolchain = _toolchain(tmp_path, "stable")
    compiler = str(toolchain / "bin" / "rustc")

    env = adapter_proxy.prepare_request_environment(
        (compiler, "-vV"),
        {"BUILD_LIMITS_COMPILER_UNRESOLVED": "proxy_unanswered"},
        str(tmp_path),
        run=_Runner(),
    )

    assert "BUILD_LIMITS_COMPILER_UNRESOLVED" not in env, env


def test_the_failures_a_request_may_send_are_exactly_the_closed_reasons() -> None:
    """The supervisor accepts a reason only if the resolver can produce it."""
    resolution = _resolution()
    declared = frozenset(typ.get_args(resolution.ResolutionFailure.__value__))

    assert declared == resolution.RESOLUTION_FAILURES, "the set and the type agree"


@given(
    start=st.just(0.0),
    delta=st.floats(
        min_value=0, max_value=1e100, allow_nan=False, allow_infinity=False
    ),
)
@example(start=1.0, delta=3.5)
@example(start=1.0, delta=61.0)
def test_proxy_timing_clamps_every_nonnegative_delta(
    tmp_path_factory: pytest.TempPathFactory, start: float, delta: float
) -> None:
    """Generated scheduler delays obey the producer millisecond ceiling."""
    root = tmp_path_factory.mktemp("proxy-clamp")
    proxy = _proxy(root)
    observed: list[int] = []
    ticks = iter((start, start + delta))
    runtime = _resolution().ResolutionRuntime(
        max_elapsed_ms=proxy_notes.MAX_PROXY_MS,
        run=_Runner(stdout="/no/such/toolchain"),
        clock=Clock(now=lambda: next(ticks)),
        on_proxy_lookup=observed.append,
    )
    sent = adapter_proxy.prepare_resolved_environment(
        runtime, (str(proxy),), {}, str(root)
    )
    assert "BUILD_LIMITS_PROXY_MS" not in sent, "resolution does not attach telemetry"
    assert sent["BUILD_LIMITS_COMPILER_UNRESOLVED"] == "proxy_answer_unusable", (
        "an unusable answer remains unresolved"
    )
    assert observed == [min(int(delta * 1000), proxy_notes.MAX_PROXY_MS)], (
        "report elapsed milliseconds up to the wire ceiling"
    )
