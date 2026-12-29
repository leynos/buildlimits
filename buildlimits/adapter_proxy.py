"""Coordinate proxy resolution and adapter-owned observation notes.

Resolution stays focused on naming a concrete compiler and measuring a proxy
query. This adapter-edge module attaches the bounded timing and retry identity
that the supervisor needs to count observations before request placement.
"""

import dataclasses as dc
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv, no shell.
import typing as typ
import uuid

from buildlimits.compiler_resolution import (
    COMPILER_VARIABLE,
    UNRESOLVED_VARIABLE,
    ResolutionRuntime,
    Runner,
    Unresolved,
)
from buildlimits.journal_native import JournalSink
from buildlimits.metrics_warning import WarningCallback, deliver_warning
from buildlimits.proxy_notes import (
    MAX_PROXY_MS,
    PROXY_ID_VARIABLE,
    PROXY_MS_VARIABLE,
    without_resolution_notes,
)
from buildlimits.timing import SYSTEM_CLOCK, Clock
from buildlimits.toolchain_env import toolchain_environment

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def report_identity_loss(message: str) -> None:
    """Send one fixed diagnostic without waiting on the adapter's stderr.

    For example, an unavailable identity source writes one native journal
    warning while the compiler request retains its timing and failure notes.
    """
    sink = JournalSink(identifier="buildlimits-adapter")
    try:
        sink.emit_warning(message)
    finally:
        sink.close()


def new_proxy_identity() -> str:
    """Create the retry token at the adapter edge, where randomness belongs.

    Returns
    -------
    str
        A random lowercase hexadecimal token shared by admission retries.
    """
    return uuid.uuid4().hex


@dc.dataclass(frozen=True, slots=True)
class ProxyLookupSettings:
    """The per-invocation clock and retry identity source for proxy notes."""

    clock: Clock = SYSTEM_CLOCK
    proxy_identity_factory: cabc.Callable[[], str] = new_proxy_identity


DEFAULT_PROXY_LOOKUP_SETTINGS = ProxyLookupSettings()


def attach_proxy_observation(
    env: dict[str, str],
    elapsed_ms: int | None,
    identity_factory: cabc.Callable[[], str],
    *,
    warn: WarningCallback = report_identity_loss,
) -> dict[str, str]:
    """Add bounded proxy notes after compiler resolution has completed.

    Parameters
    ----------
    env : dict[str, str]
        The compiler environment prepared for the supervisor.
    elapsed_ms : int | None
        The measured proxy-query duration, when a query ran.
    identity_factory : Callable[[], str]
        The source for an identifier shared by physical admission retries.

    Returns
    -------
    dict[str, str]
        The same mapping with optional proxy notes attached. An unavailable
        identifier source does not discard a timing or failure reason.
    """
    has_observation = elapsed_ms is not None or UNRESOLVED_VARIABLE in env
    if not has_observation:
        return env
    try:
        env[PROXY_ID_VARIABLE] = identity_factory()
    except OSError:
        deliver_warning(warn, "buildlimits: proxy retry identity unavailable")
    if elapsed_ms is not None:
        env[PROXY_MS_VARIABLE] = str(elapsed_ms)
    return env


def prepare_compile_environment(
    argv: cabc.Sequence[str],
    env: cabc.Mapping[str, str],
    cwd: str,
    *,
    settings: ProxyLookupSettings = DEFAULT_PROXY_LOOKUP_SETTINGS,
) -> dict[str, str]:
    """Resolve the compiler, then attach adapter-owned lookup notes.

    Parameters
    ----------
    argv : Sequence[str]
        The compiler invocation after cache-layer removal.
    env : Mapping[str, str]
        The caller's environment.
    cwd : str
        The caller's working directory.
    settings : ProxyLookupSettings
        The injected measurement clock and identifier source for this call.

    Returns
    -------
    dict[str, str]
        A compiler environment with optional bounded proxy notes attached.
    """
    elapsed_ms: list[int] = []
    runtime = ResolutionRuntime(
        max_elapsed_ms=MAX_PROXY_MS,
        clock=settings.clock,
        on_proxy_lookup=elapsed_ms.append,
    )
    prepared = prepare_resolved_environment(runtime, argv, env, cwd)
    return attach_proxy_observation(
        prepared,
        elapsed_ms[0] if elapsed_ms else None,
        settings.proxy_identity_factory,
    )


def prepare_resolved_environment(
    runtime: ResolutionRuntime,
    argv: cabc.Sequence[str],
    env: cabc.Mapping[str, str],
    cwd: str,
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
    found = runtime.resolve_compiler(argv, sent, cwd)
    if isinstance(found, Unresolved):
        sent[UNRESOLVED_VARIABLE] = found.reason
    elif found.path != argv[0]:
        sent[COMPILER_VARIABLE] = found.path
        sent = toolchain_environment((found.path, *argv[1:]), sent, cwd)
    return sent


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
    return prepare_resolved_environment(
        ResolutionRuntime(max_elapsed_ms=MAX_PROXY_MS, run=run), argv, env, cwd
    )
