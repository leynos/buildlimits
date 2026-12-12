"""Resolve a rustup proxy to its concrete compiler before admission.

sccache bypasses a shim that forwards to a rustup proxy, so the supervisor
wraps only a concrete toolchain ``rustc`` (ADR 014 D2). Resolving the proxy
needs rustup's own toolchain choice, which depends on ``RUSTUP_TOOLCHAIN``, the
``rust-toolchain`` files above the working directory and rustup's overrides, so
the adapter asks the proxy rather than re-implementing it, and never caches the
answer. The answer travels in the request environment, leaving ``argv`` and
therefore every request identity untouched.
"""

import os
import shutil

# ruff: ignore[suspicious-subprocess-import] - fixed argv, no shell.
import subprocess
import typing as typ
from pathlib import Path

from buildlimits.compiler_shim import is_rustup_proxy
from buildlimits.toolchain_env import toolchain_environment

if typ.TYPE_CHECKING:
    import collections.abc as cabc

COMPILER_VARIABLE = "BUILD_LIMITS_COMPILER"
"""The request-environment variable that carries the resolved compiler."""

RESOLUTION_TIMEOUT_SECONDS = 10.0

type Runner = cabc.Callable[..., subprocess.CompletedProcess[str]]


def _locate(program: str, env: cabc.Mapping[str, str], cwd: str) -> Path | None:
    """Find the executable a caller named, as the request's environment would.

    Returns
    -------
    Path | None
        An absolute path, or ``None`` when nothing is found.
    """
    if "/" in program:
        path = Path(program)
        return path if path.is_absolute() else Path(cwd) / path
    found = shutil.which(program, path=env.get("PATH"))
    return None if found is None else Path(found)


def concrete_compiler(
    argv: cabc.Sequence[str],
    env: cabc.Mapping[str, str],
    cwd: str,
    *,
    run: Runner = subprocess.run,
) -> str | None:
    """Return the concrete compiler a request would run, or ``None``.

    A concrete compiler is returned as found, with no process started. A proxy
    is asked for its sysroot, with the request's own environment and working
    directory, and its answer's own ``rustc`` is returned. An explicit
    ``+toolchain`` argument is not resolved, because the supervisor could not
    be handed an argv consistent with it.

    Parameters
    ----------
    argv : Sequence[str]
        The compiler invocation, compiler first.
    env : Mapping[str, str]
        The request's environment.
    cwd : str
        The request's working directory.
    run : Runner
        The process runner, replaceable in tests.

    Returns
    -------
    str | None
        The concrete compiler's absolute path, or ``None`` when it cannot be
        determined.

    Examples
    --------
    ``concrete_compiler(("/tc/bin/rustc", "-vV"), {}, "/")`` is
    ``"/tc/bin/rustc"`` for an existing concrete compiler.
    """
    path = _locate(argv[0], env, cwd) if argv else None
    if path is None:
        return None
    if not is_rustup_proxy(path):
        return str(path)
    if len(argv) > 1 and argv[1].startswith("+"):
        return None
    return _ask_proxy(path, env, cwd, run)


def _ask_proxy(
    proxy: Path, env: cabc.Mapping[str, str], cwd: str, run: Runner
) -> str | None:
    """Ask a proxy for its sysroot and return that sysroot's compiler.

    Returns
    -------
    str | None
        The concrete compiler, or ``None`` when the proxy cannot say or its
        answer is not an executable, non-proxy file.
    """
    try:
        completed = run(
            [str(proxy), "--print", "sysroot"],
            env=dict(env),
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=RESOLUTION_TIMEOUT_SECONDS,
        )
    except OSError, subprocess.SubprocessError:
        return None
    lines = completed.stdout.strip().splitlines() if completed.returncode == 0 else []
    if not lines:
        return None
    candidate = Path(lines[-1].strip()) / "bin" / proxy.name
    if not (candidate.is_file() and _is_executable(candidate)):
        return None
    return None if is_rustup_proxy(candidate) else str(candidate)


def _is_executable(path: Path) -> bool:
    """Report whether the current user may execute ``path``.

    Returns
    -------
    bool
        ``True`` when the file is executable.
    """
    return os.access(path, os.X_OK)


def request_environment(
    argv: cabc.Sequence[str],
    env: cabc.Mapping[str, str],
    cwd: str,
    *,
    run: Runner = subprocess.run,
) -> dict[str, str]:
    """Return the environment to send, naming the concrete compiler if it moved.

    Any caller-supplied value is dropped first: only this function's own answer
    may name the compiler the supervisor wraps.

    Parameters
    ----------
    argv : Sequence[str]
        The compiler invocation, compiler first.
    env : Mapping[str, str]
        The request's environment.
    cwd : str
        The request's working directory.
    run : Runner
        The process runner, replaceable in tests.

    Returns
    -------
    dict[str, str]
        A copy of ``env`` with ``BUILD_LIMITS_COMPILER`` set when the concrete
        compiler differs from ``argv[0]``, and the loader path repaired for
        that compiler as rustup would have repaired it.
    """
    sent = {name: value for name, value in env.items() if name != COMPILER_VARIABLE}
    found = concrete_compiler(argv, sent, cwd, run=run)
    if found is not None and found != argv[0]:
        sent[COMPILER_VARIABLE] = found
        # Rustup prepends the toolchain's lib directory to a poisoned loader
        # path; the shim runs the concrete compiler directly, so it must
        # arrive already repaired.
        sent = toolchain_environment((found, *argv[1:]), sent, cwd)
    return sent
