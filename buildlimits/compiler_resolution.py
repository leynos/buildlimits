"""Resolve a rustup proxy to its concrete compiler before admission.

sccache bypasses a shim that forwards to a rustup proxy, so the supervisor
wraps only a concrete toolchain ``rustc`` (ADR 014 D2). Resolving the proxy
needs rustup's own toolchain choice, which depends on ``RUSTUP_TOOLCHAIN``, the
``rust-toolchain`` files above the working directory and rustup's overrides, so
the adapter asks the proxy rather than re-implementing it, and never caches the
answer. The answer travels in the request environment, leaving ``argv`` and
therefore every request identity untouched.
"""

import dataclasses as dc
import os
import shutil

# ruff: ignore[suspicious-subprocess-import] - fixed argv, no shell.
import subprocess
import typing as typ
from pathlib import Path

from buildlimits.compiler_shim import ShimError, is_rustup_proxy
from buildlimits.metrics_schema import RESOLUTION_FAILURES as RESOLUTION_FAILURES
from buildlimits.timing import SYSTEM_CLOCK, Clock
from buildlimits.toolchain_env import toolchain_environment

if typ.TYPE_CHECKING:
    import collections.abc as cabc

COMPILER_VARIABLE = "BUILD_LIMITS_COMPILER"
"""The request-environment variable that carries the resolved compiler."""

UNRESOLVED_VARIABLE = "BUILD_LIMITS_COMPILER_UNRESOLVED"
"""The request-environment variable that carries why no compiler was named.

Only the closed :data:`ResolutionFailure` values are ever sent or accepted, so
the supervisor can count the reason without reading anything free-form."""

RESOLUTION_TIMEOUT_SECONDS = 10.0

type Runner = cabc.Callable[..., subprocess.CompletedProcess[str]]
type ProxyLookupObserver = cabc.Callable[[int], None]

type ResolutionFailure = typ.Literal[
    "no_compiler",
    "toolchain_argument",
    "proxy_unanswered",
    "proxy_answer_unusable",
    "proxy_check_failed",
]
"""Why no concrete compiler could be named: nothing to run, an explicit
``+toolchain``, a proxy that did not answer, an answer that is not a usable
non-proxy compiler, or a compiler the file system could not be asked about."""

PROXY_ID_VARIABLE = "BUILD_LIMITS_PROXY_ID"
PROXY_MS_VARIABLE = "BUILD_LIMITS_PROXY_MS"
MAX_PROXY_MS = 60_000
"""Allow for scheduler delay beyond the ten-second subprocess timeout."""


@dc.dataclass(frozen=True, slots=True)
class Resolved:
    """A concrete compiler was named."""

    path: str
    """The compiler path, absolute unless the caller supplied a relative path."""


@dc.dataclass(frozen=True, slots=True)
class Unresolved:
    """No concrete compiler could be named, for a known reason."""

    reason: ResolutionFailure
    """The closed reason for the failure."""


type Resolution = Resolved | Unresolved


@dc.dataclass(frozen=True, slots=True)
class ResolutionRuntime:
    """Dependencies for one compiler resolution and its optional observation."""

    run: Runner = subprocess.run
    clock: Clock = SYSTEM_CLOCK
    on_proxy_lookup: ProxyLookupObserver | None = None

    def resolve_compiler(
        self, argv: cabc.Sequence[str], env: cabc.Mapping[str, str], cwd: str
    ) -> Resolution:
        """Name a compiler, measuring a proxy query through the injected clock.

        Parameters
        ----------
        argv : Sequence[str]
            The compiler invocation, compiler first.
        env : Mapping[str, str]
            The request's environment.
        cwd : str
            The request's working directory.

        Returns
        -------
        Resolution
            The concrete compiler or a closed reason, with query duration when
            a rustup proxy ran.
        """
        if self.on_proxy_lookup is None:
            return resolve_compiler_may_start_proxy(argv, env, cwd, run=self.run)
        runner = _MeasuredRunner(self.run, self.clock, self.on_proxy_lookup)
        try:
            return resolve_compiler_may_start_proxy(argv, env, cwd, run=runner)
        finally:
            runner.observe_completion()

    def prepare_environment(
        self, argv: cabc.Sequence[str], env: cabc.Mapping[str, str], cwd: str
    ) -> dict[str, str]:
        """Return a compiler environment with only resolution choices applied.

        Parameters
        ----------
        argv : Sequence[str]
            The compiler invocation, compiler first.
        env : Mapping[str, str]
            The request's environment.
        cwd : str
            The request's working directory.

        Returns
        -------
        dict[str, str]
            A fresh environment with the concrete compiler or closed failure
            reason. Observation notes remain the adapter's responsibility.
        """
        sent = without_resolution_notes(env)
        sent.pop(COMPILER_VARIABLE, None)
        found = self.resolve_compiler(argv, sent, cwd)
        if isinstance(found, Unresolved):
            sent[UNRESOLVED_VARIABLE] = found.reason
        elif found.path != argv[0]:
            sent[COMPILER_VARIABLE] = found.path
            sent = toolchain_environment((found.path, *argv[1:]), sent, cwd)
        return sent


@dc.dataclass(slots=True)
class _MeasuredRunner:
    """Measure one proxy call through answer validation with an injected clock."""

    runner: Runner
    clock: Clock
    observer: ProxyLookupObserver
    started_at: float | None = None

    def __call__(
        self, *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        """Start the proxy query and remember its monotonic start.

        Returns
        -------
        subprocess.CompletedProcess[str]
            The proxy process result from the injected runner.
        """
        self.started_at = self.clock.now()
        return self.runner(*args, **kwargs)

    def observe_completion(self) -> None:
        """Report elapsed query and validation time after resolution returns."""
        if self.started_at is None:
            return
        elapsed_ms = min(
            int(max(0.0, self.clock.now() - self.started_at) * 1000), MAX_PROXY_MS
        )
        self.observer(elapsed_ms)


def locate_program(program: str, env: cabc.Mapping[str, str], cwd: str) -> Path | None:
    """Find the executable a caller named, as the request's environment would.

    The adapter and the supervisor both use this, so one request is searched
    the same way by each: relative ``PATH`` entries are anchored at ``cwd``.

    Returns
    -------
    Path | None
        An absolute path, or ``None`` when nothing is found.
    """
    if "/" in program:
        path = Path(program)
        return path if path.is_absolute() else Path(cwd) / path
    found = shutil.which(program, path=_request_search_path(env.get("PATH"), cwd))
    return None if found is None else Path(found)


def _request_search_path(search_path: str | None, cwd: str) -> str:
    """Anchor relative ``PATH`` entries, and empty ones, at the request's directory.

    ``shutil.which`` would otherwise test ``toolchain/bin/rustc`` against the
    supervisor's working directory and return a relative path that no later
    step accepts. A request with no ``PATH`` at all is searched on
    :data:`os.defpath`, as the child it starts would be, and never on the
    adapter's own ``PATH``, which the child does not inherit.

    Returns
    -------
    str
        The search path with every entry absolute.

    Examples
    --------
    >>> _request_search_path("bin:/usr/bin", "/work").split(os.pathsep)
    ['/work/bin', '/usr/bin']
    >>> _request_search_path(None, "/work") == os.defpath
    True
    """
    root = Path(cwd)
    entries = (os.defpath if search_path is None else search_path).split(os.pathsep)
    return os.pathsep.join(str(root / entry) for entry in entries)


def resolve_compiler_may_start_proxy(
    argv: cabc.Sequence[str],
    env: cabc.Mapping[str, str],
    cwd: str,
    *,
    run: Runner = subprocess.run,
) -> Resolution:
    """Name the concrete compiler a request would run, or say why not.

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
    Resolution
        :class:`Resolved` with the concrete compiler's path, or
        :class:`Unresolved` with the closed reason it could not be determined.

    Examples
    --------
    ``resolve_compiler_may_start_proxy(("/tc/bin/rustc", "-vV"), {}, "/")`` is
    ``Resolved("/tc/bin/rustc")`` for an existing concrete compiler.
    """
    path = locate_program(argv[0], env, cwd) if argv else None
    if path is None:
        return Unresolved("no_compiler")
    try:
        is_proxy = is_rustup_proxy(path)
    except ShimError:
        return Unresolved("proxy_check_failed")
    if not is_proxy:
        return Resolved(str(path))
    if len(argv) > 1 and argv[1].startswith("+"):
        return Unresolved("toolchain_argument")
    return _ask_proxy(path, env, cwd, run)


def _ask_proxy(
    proxy: Path, env: cabc.Mapping[str, str], cwd: str, run: Runner
) -> Resolution:
    """Ask a proxy for its sysroot and return that sysroot's compiler.

    Returns
    -------
    Resolution
        The concrete compiler, ``proxy_unanswered`` when the proxy cannot say,
        or ``proxy_answer_unusable`` when its answer is not an executable,
        non-proxy file.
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
        return Unresolved("proxy_unanswered")
    lines = completed.stdout.strip().splitlines() if completed.returncode == 0 else []
    if not lines:
        return Unresolved("proxy_unanswered")
    candidate = Path(lines[-1].strip()) / "bin" / proxy.name
    if not (candidate.is_file() and _is_executable(candidate)):
        return Unresolved("proxy_answer_unusable")
    try:
        is_proxy = is_rustup_proxy(candidate)
    except ShimError:
        return Unresolved("proxy_check_failed")
    if is_proxy:
        return Unresolved("proxy_answer_unusable")
    return Resolved(str(candidate))


def _is_executable(path: Path) -> bool:
    """Report whether the current user may execute ``path``.

    Returns
    -------
    bool
        ``True`` when the file is executable.
    """
    return os.access(path, os.X_OK)


def without_resolution_notes(env: cabc.Mapping[str, str]) -> dict[str, str]:
    """Strip adapter observations before another lookup or compiler launch.

    Returns
    -------
    dict[str, str]
        A fresh environment retaining compiler and marker choices for the
        caller to handle. For example, a proxy duration is never forwarded.
    """
    clean = dict(env)
    for name in (PROXY_ID_VARIABLE, PROXY_MS_VARIABLE, UNRESOLVED_VARIABLE):
        clean.pop(name, None)
    return clean


def prepare_request_environment(
    argv: cabc.Sequence[str],
    env: cabc.Mapping[str, str],
    cwd: str,
    *,
    run: Runner = subprocess.run,
) -> dict[str, str]:
    """Run the resolution and return the environment to send with the request.

    Resolving may start the rustup proxy, which is why this is named for what it
    does rather than as a query. The environment names the concrete compiler if
    it moved. Any caller-supplied value is dropped first: only this function's
    own answer may name the compiler the supervisor wraps.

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
        that compiler as rustup would have repaired it, or with
        ``BUILD_LIMITS_COMPILER_UNRESOLVED`` set to the closed reason when no
        compiler could be named.
    """
    return ResolutionRuntime(run=run).prepare_environment(argv, env, cwd)
