"""Compiler adapters: ``RUSTC_WRAPPER`` and ``RUSTDOC`` entry points.

Cargo calls rustc as ``<adapter> <compiler> <arguments...>`` and rustdoc as
``<adapter> <arguments...>``. Requests preserve caller arguments, cwd, environment,
attributes and descriptors. Compiler streams remain unchanged; heartbeats use
stderr. Nested tools reuse admission through ``/proc/self/cgroup`` membership;
only the supervisor creates scopes and kills survivors before restart admission.
"""

import dataclasses as dc
import enum
import os
import signal as signal
import sys
import typing as typ
from pathlib import Path

from buildlimits import attributes, cgroups, config
from buildlimits import descriptors as descriptors
from buildlimits.adapter_connection import SYSTEM_DIALLER as SYSTEM_DIALLER
from buildlimits.adapter_connection import AdapterError as AdapterError
from buildlimits.adapter_connection import Dialler as Dialler
from buildlimits.adapter_connection import connect as connect
from buildlimits.adapter_connection import send_compile_request
from buildlimits.adapter_connection import unix_socket as unix_socket
from buildlimits.adapter_execution import (
    DEFAULT_UNAVAILABLE_SECONDS as DEFAULT_UNAVAILABLE_SECONDS,
)
from buildlimits.adapter_execution import RequestContext as RequestContext
from buildlimits.adapter_execution import run as _run_with_retry_policy
from buildlimits.adapter_execution import run_strict_once as _run_strict_once_policy
from buildlimits.adapter_invocation import BusyError as BusyError
from buildlimits.adapter_invocation import (
    Invocation,
    dispatch_admitted,
    exec_exempt_query,
    record_exempt_query,
    should_use_cache,
)
from buildlimits.adapter_invocation import RestartingError as RestartingError
from buildlimits.adapter_metrics import (
    note_nested_lease_refusal,
    record_rejection,
)
from buildlimits.adapter_replies import await_result as _await_result
from buildlimits.adapter_signals import _reproduce as _reproduce
from buildlimits.compiler_argv import compiler_argv
from buildlimits.compiler_resolution import prepare_request_environment
from buildlimits.heartbeat import write_line as _stderr
from buildlimits.lease_custody import (
    CONTROL,
    LEASES,
    mark_handoff_close_on_exec,
    read_handoff,
)
from buildlimits.lease_fds import release_and_warn as _release_leases
from buildlimits.protocol import (
    ProtocolError,
)
from buildlimits.rustc_query import is_toolchain_query
from buildlimits.rustdoc import RustdocError, resolve_rustdoc
from buildlimits.timing import SYSTEM_CLOCK, SYSTEM_RETRY_WAIT, RetryWait
from buildlimits.toolchain_env import toolchain_environment

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.metrics import MetricsPort
    from buildlimits.protocol import Exit

DEFAULT_COMPILERS_SLICE = "buildlimits-compilers.slice"
USAGE_STATUS = 2
FAILURE_STATUS = 1


class MainDecision(enum.Enum):
    """Select the adapter path before applying its effects."""

    ADMITTED = "admitted"
    EXEMPT_QUERY = "exempt_query"
    REQUEST_ADMISSION = "request_admission"


@dc.dataclass(frozen=True, slots=True)
class MainOptions:
    """Optional dispatch and observability inputs for ``_main``."""

    exempt_queries: bool = False
    control: int | None = None
    metrics: MetricsPort | None = None
    clock: cabc.Callable[[], float] = SYSTEM_CLOCK.now


def in_admitted_scope(env: cabc.Mapping[str, str]) -> bool:
    """Decide whether this process already runs inside an admitted scope.

    Returns
    -------
    bool
        Whether the process's own control group is a compiler scope.
    """
    own = cgroups.own_path()
    if own is None:
        return False
    slice_unit = env.get("BUILD_LIMITS_COMPILERS_SLICE", DEFAULT_COMPILERS_SLICE)
    return cgroups.is_admitted_scope(own, slice_unit)


def run(
    invocation: Invocation,
    *,
    retry: RetryWait = SYSTEM_RETRY_WAIT,
    metrics: MetricsPort | None = None,
) -> int:
    """Run an ordinary compiler invocation with bounded restart retries.

    Returns
    -------
    int
        The compiler's exit status. A compiler killed by a signal is
        reproduced by killing this process with the same signal.

    Raises
    ------
    AdapterError
        If the supervisor cannot be reached or refuses the request.
    KeyboardInterrupt
        If the interpreter interrupts the invocation.
    """  # ruff: ignore[extraneous-docstring-exception] - AdapterError propagates from admission helpers.
    return _run_with_retry_policy(
        invocation,
        retry=retry,
        metrics=metrics,
        request_once=_request_once,
    )


def run_strict_once(
    invocation: Invocation,
    *,
    control: int,
    metrics: MetricsPort | None = None,
) -> int:
    """Run one strict lease invocation without retrying its custody offer.

    Parameters
    ----------
    invocation : Invocation
        Compiler argv, effective environment and cache policy.
    control : int
        The validated custody socket, transferred after compiler target rights.
    metrics : MetricsPort | None
        Optional output for the adapter's bounded terminal record.

    Returns
    -------
    int
        The compiler's exit status.

    Raises
    ------
    AdapterError
        If the supervisor cannot be reached or refuses the request.
    BusyError
        If the strict request encounters descriptor pressure before recording.
    KeyboardInterrupt
        If the interpreter interrupts the invocation.
    """  # ruff: ignore[extraneous-docstring-exception] - AdapterError propagates from admission helpers.
    return _run_strict_once_policy(
        invocation,
        control=control,
        metrics=metrics,
        request_once=_request_once,
    )


def _request_once(
    invocation: Invocation,
    context: RequestContext,
) -> Exit:
    """Recapture caller descriptors for one bounded admission attempt.

    Returns
    -------
    Exit
        Completed compiler status, after queued progress or admission.

    Raises
    ------
    AdapterError
        If descriptor capture and encoding exhaust the admission deadline.
    """
    attempt, heartbeat = context.attempt, context.heartbeat
    deadline, summary = attempt.deadline, attempt.summary
    env = dict(invocation.env)
    try:
        conn = connect(
            config.supervisor_socket(env),
            deadline,
            heartbeat,
            Dialler(attempted=summary.attempted),
        )
    except AdapterError:
        summary.outcome = "connect_timeout"
        raise
    with conn:
        send_compile_request(
            conn,
            invocation,
            context,
        )
        return _await_result(conn, heartbeat, attempt, deadline=deadline)


def _main(
    argv: list[str],
    *,
    cacheable: bool,
    options: MainOptions = MainOptions(),
) -> int:
    """Run an adapter entry point.

    Returns
    -------
    int
        The compiler's exit status, or the adapter's own failure status.
    """
    if not argv:
        _stderr("build-limits: no compiler given")
        return USAGE_STATUS
    try:
        cwd = str(Path.cwd())
        env = toolchain_environment(argv, os.environ, cwd)
        decision = _main_decision(
            argv,
            env,
            cwd,
            exempt_queries=options.exempt_queries,
        )
        if decision is not MainDecision.REQUEST_ADMISSION:
            _perform_dispatch(argv, env, decision, options)
        cacheable = should_use_cache(
            cacheable=cacheable, has_lease=options.control is not None
        )
        if cacheable:
            env = prepare_request_environment(compiler_argv(tuple(argv)), env, cwd)
        invocation = Invocation(argv, cacheable, env)
        if options.control is None:
            return run(invocation, metrics=options.metrics)
        return run_strict_once(
            invocation, control=options.control, metrics=options.metrics
        )
    except (
        AdapterError,
        attributes.AttributeCaptureError,
        ProtocolError,
        OSError,
    ) as error:
        _stderr(f"build-limits: {error}")
        return FAILURE_STATUS


def _perform_dispatch(
    argv: list[str],
    env: dict[str, str],
    decision: MainDecision,
    options: MainOptions,
) -> None:
    """Apply a decision that bypasses supervised request admission."""
    match decision:
        case MainDecision.ADMITTED:
            note_nested_lease_refusal(options.clock, options.control)
            dispatch_admitted(argv, env, options.control)
        case MainDecision.EXEMPT_QUERY:
            record_exempt_query(argv, env, metrics=options.metrics)
            exec_exempt_query(argv, env)
        case MainDecision.REQUEST_ADMISSION:
            return


def _main_decision(
    argv: list[str],
    env: cabc.Mapping[str, str],
    cwd: str,
    *,
    exempt_queries: bool,
) -> MainDecision:
    """Classify an invocation before applying nested or exemption effects.

    Parameters
    ----------
    argv : list[str]
        Compiler arguments to classify.
    env : Mapping[str, str]
        Effective toolchain environment.
    cwd : str
        Working directory for query classification.
    exempt_queries : bool
        Whether safe toolchain queries may bypass admission.

    Returns
    -------
    MainDecision
        The admitted, exempt-query or normal-admission path.
    """
    if in_admitted_scope(env):
        return MainDecision.ADMITTED
    if exempt_queries and is_toolchain_query(argv, env, cwd):
        return MainDecision.EXEMPT_QUERY
    return MainDecision.REQUEST_ADMISSION


def rustc_main() -> int:
    """Run the ``RUSTC_WRAPPER`` adapter.

    Returns
    -------
    int
        Compiler exit status.
    """
    return _entry(rustdoc=False)


def _entry(*, rustdoc: bool) -> int:
    """Prepare lease inheritance before resolving either compiler.

    Returns
    -------
    int
        Adapter exit status.
    """
    try:
        handoff = read_handoff(os.environ)
    except ValueError:
        record_rejection(SYSTEM_RETRY_WAIT.clock.now, "invalid_offer")
        _stderr("build-limits: invalid resource lease offer")
        return FAILURE_STATUS
    except OSError:
        record_rejection(SYSTEM_RETRY_WAIT.clock.now, "custodian_unavailable")
        _stderr("build-limits: resource lease custodian unavailable")
        return FAILURE_STATUS
    if handoff is not None:
        try:
            mark_handoff_close_on_exec(handoff)
        except OSError:
            record_rejection(SYSTEM_RETRY_WAIT.clock.now, "descriptor_unavailable")
            _stderr("build-limits: resource lease descriptors unavailable")
            return FAILURE_STATUS
        os.environ.pop(LEASES, None)
        os.environ.pop(CONTROL, None)
    _release_leases()
    control = None if handoff is None else handoff.control
    if not rustdoc:
        return _main(
            sys.argv[1:],
            cacheable=True,
            options=MainOptions(exempt_queries=control is None, control=control),
        )
    try:
        real = resolve_rustdoc(os.environ, str(Path.cwd()))
    except RustdocError as error:
        _stderr(f"build-limits: {error}")
        return FAILURE_STATUS
    return _main(
        [real, *sys.argv[1:]],
        cacheable=False,
        options=MainOptions(control=control),
    )


def rustdoc_main() -> int:
    """Run the rustdoc adapter.

    Returns
    -------
    int
        Compiler exit status.
    """
    return _entry(rustdoc=True)


if __name__ == "__main__":
    sys.exit(rustc_main())
