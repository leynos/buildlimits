"""Share adapter invocation policy, preflight and terminal reporting.

``dispatch_admitted`` executes a compiler already inside an admitted scope
and rejects nested lease handoffs. ``should_use_cache`` keeps strict requests
out of shared caches. ``prepare_handoff`` validates and marks offered lease
descriptors. ``consume_handoff_environment`` removes their offer variables
before the entry point resolves or executes a compiler.
``record_exempt_query`` records one classified toolchain query.
``exec_exempt_query`` then replaces the adapter with that query.
``adapter_connection`` defines the connection errors that reach this boundary.
``adapter_metrics`` owns the metric summary for the invocation.
"""

import dataclasses
import enum
import fcntl
import os
import typing as typ

from buildlimits import lease_custody
from buildlimits.adapter_connection import AdapterError, BusyError, RestartingError
from buildlimits.adapter_metrics import AdapterMetrics
from buildlimits.compiler_argv import compiler_argv
from buildlimits.heartbeat import Heartbeat, crate_label, heartbeat_seconds
from buildlimits.lease_offer import CONTROL, LEASES, read_handoff
from buildlimits.protocol import Refused
from buildlimits.timing import SYSTEM_CLOCK

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits import lease_handoff, metrics, tracing


class LeasePreflightFailure(enum.StrEnum):
    """Fixed offer-validation failures that adapter entry points can report."""

    INVALID_OFFER = "invalid_offer"
    CUSTODIAN_UNAVAILABLE = "custodian_unavailable"
    DESCRIPTOR_UNAVAILABLE = "descriptor_unavailable"

    @property
    def message(self) -> str:
        """Fixed user-facing explanation for this outcome."""
        return _LEASE_PREFLIGHT_MESSAGES[self]


_LEASE_PREFLIGHT_MESSAGES = {
    LeasePreflightFailure.INVALID_OFFER: "invalid resource lease offer",
    LeasePreflightFailure.CUSTODIAN_UNAVAILABLE: "resource lease custodian unavailable",
    LeasePreflightFailure.DESCRIPTOR_UNAVAILABLE: (
        "resource lease descriptors unavailable"
    ),
}


def prepare_handoff(
    env: cabc.Mapping[str, str],
) -> lease_handoff.LeaseHandoff | LeasePreflightFailure | None:
    """Validate a lease offer and mark accepted descriptors close-on-exec.

    The caller owns environment mutation and metrics for a returned failure.

    Returns
    -------
    lease_handoff.LeaseHandoff | LeasePreflightFailure | None
        Validated handoff, typed failure or no lease offer.
    """
    try:
        handoff = read_handoff(env)
    except ValueError:
        return LeasePreflightFailure.INVALID_OFFER
    except OSError:
        return LeasePreflightFailure.CUSTODIAN_UNAVAILABLE
    if handoff is None:
        return None
    try:
        mark_handoff_close_on_exec(handoff)
    except OSError:
        return LeasePreflightFailure.DESCRIPTOR_UNAVAILABLE
    return handoff


class QueuedRestartError(RestartingError):
    """A restart that interrupted a request which had been queued."""

    recorded = True


@dataclasses.dataclass(frozen=True, slots=True)
class Invocation:
    """What one adapter invocation asks the supervisor to run.

    Attributes
    ----------
    argv : Sequence[str]
        The real compiler's argument vector.
    cacheable : bool
        Whether the supervisor may compose the compiler with the cache.
    env : Mapping[str, str]
        The environment to send and to read the adapter settings from; a
        snapshot of this process's own unless the caller computed another.
    """

    argv: cabc.Sequence[str]
    cacheable: bool
    env: cabc.Mapping[str, str] = dataclasses.field(
        default_factory=lambda: dict(os.environ)
    )


@dataclasses.dataclass(slots=True)
class Progress:
    """What the supervisor has acknowledged for one request so far.

    Attributes
    ----------
    recorded : bool
        The request was acknowledged as queued.
    admitted : bool
        The compiler was admitted, so it may have run.
    """

    recorded: bool = False
    admitted: bool = False

    def restart(
        self,
        reason: str,
        *,
        failure_category: str = "supervisor_unavailable",
        stop_mode: str = "unknown",
    ) -> RestartingError:
        """Describe a supervisor lost before the compiler was admitted.

        Parameters
        ----------
        reason : str
            The refusal or connection fault.
        failure_category : str
            Fixed category for the trace summary.
        stop_mode : str
            Fixed stop mode when the supervisor reported one.

        Returns
        -------
        RestartingError
            The restart, marked queued when the request had been acknowledged.
        """
        return (QueuedRestartError if self.recorded else RestartingError)(
            reason,
            failure_category=failure_category,
            stop_mode=stop_mode,
        )


@dataclasses.dataclass(slots=True)
class AdmissionAttempt:
    """Admission attempts share the invocation's deadline and terminal observer.

    Attributes
    ----------
    deadline : float
        Overall monotonic deadline, never reset by a transient busy refusal.
        Only a restart moves it, to a fresh unavailability window.
    summary : AdapterMetrics
        One terminal observer shared by every physical admission attempt.
    tracer : tracing.JournalTracer | None
        Optional tracer, initialized lazily from the first restart otherwise.
    """

    deadline: float
    summary: AdapterMetrics
    restart_announced: bool = False
    tracer: tracing.JournalTracer | None = None
    restart_span: tracing._OtelSpan | None = None
    restart_attempts: int = 0
    restart_failure_category: str = "unknown"
    restart_stop_mode: str = "unknown"

    def admitted(self) -> None:
        """End a restart span at admission, before the compiler starts."""
        self.finish_restart("admitted")

    def finish_restart(
        self,
        outcome: str,
        *,
        failure_category: str | None = None,
    ) -> None:
        """End a pending retry span once with bounded terminal attributes."""
        span, self.restart_span = self.restart_span, None
        if span is None:
            return
        span.finish(
            outcome=outcome,
            failure_category=failure_category or self.restart_failure_category,
            stop_mode=self.restart_stop_mode,
            retry_attempt=self.restart_attempts,
        )


def refusal(reply: Refused, progress: Progress) -> AdapterError:
    """Classify a refusal as retryable or final.

    Parameters
    ----------
    reply : Refused
        The supervisor's refusal.
    progress : Progress
        What the supervisor had acknowledged before it refused.

    Returns
    -------
    AdapterError
        A restart or, before the request is recorded, a busy refusal, which the
        caller retries; otherwise the final failure with the supervisor's text.
    """
    match reply:
        case Refused(reason="restarting", message=message):
            return progress.restart(
                message,
                failure_category="restart_refusal",
                stop_mode="graceful",
            )
        case Refused(reason="busy", message=message) if not progress.recorded:
            return BusyError(message)
        case _:
            return AdapterError(reply.message)


def dispatch_admitted(
    argv: list[str], env: dict[str, str], control: int | None
) -> typ.Never:
    """Replace the adapter with the nested compiler in its existing scope.

    Raises
    ------
    AdapterError
        If nested execution would bypass a strict lease offer.

    Examples
    --------
    A nested rustc without a lease reuses its parent's admission.
    """
    if control is not None:
        msg = "nested lease handoff refused"
        raise AdapterError(msg)
    os.execvpe(argv[0], argv, env)  # ruff: ignore[start-process-with-no-shell] - already admitted; become the compiler.


def should_use_cache(*, cacheable: bool, has_lease: bool) -> bool:
    """Apply the single cache policy for ordinary and strict requests.

    Parameters
    ----------
    cacheable : bool
        Whether the adapter entry point permits cache composition.
    has_lease : bool
        Whether the invocation carries a strict resource lease.

    Returns
    -------
    bool
        Whether the request may use a configured cache.

    Examples
    --------
    A strict request is always direct::

        assert not should_use_cache(cacheable=True, has_lease=True)
    """
    return lease_custody.cache_permitted(cacheable=cacheable, strict=has_lease)


def record_exempt_query(
    argv: list[str],
    env: dict[str, str],
    *,
    metrics: metrics.MetricsPort | None = None,
    clock: cabc.Callable[[], float] = SYSTEM_CLOCK.now,
) -> None:
    """Record one toolchain query after its caller has classified it as safe.

    Parameters
    ----------
    argv : list[str]
        The compiler argv used to label the exemption.
    env : dict[str, str]
        The effective toolchain environment for heartbeat settings.
    metrics : metrics.MetricsPort | None
        Optional output for the adapter's bounded terminal record.
    clock : Callable[[], float]
        Monotonic clock used by the exempt-query heartbeat and summary.

    Examples
    --------
    An allow-listed query contributes one exempt outcome record.
    """
    heartbeat = Heartbeat(crate_label(argv), heartbeat_seconds(env), clock=clock)
    AdapterMetrics(heartbeat.clock, heartbeat.phase_started, metrics).exempted()


def exec_exempt_query(argv: list[str], env: dict[str, str]) -> typ.NoReturn:
    """Replace this adapter process with the already classified toolchain query.

    Raises
    ------
    OSError
        The requested compiler could not be executed.

    Examples
    --------
    A verified version query replaces the adapter with the real compiler.
    """  # ruff: ignore[extraneous-docstring-exception] - os.execvpe propagates OSError.
    compiler = compiler_argv(tuple(argv))
    os.execvpe(compiler[0], compiler, env)  # ruff: ignore[start-process-with-no-shell] - query is proven not to compile; become rustc directly.


def mark_handoff_close_on_exec(handoff: lease_handoff.LeaseHandoff) -> None:
    """Mark every accepted hold-only descriptor close-on-exec.

    Raises
    ------
    OSError
        A descriptor could not be marked close-on-exec.
    """  # ruff: ignore[extraneous-docstring-exception] - fcntl can fail for a stale descriptor.
    for fd in (*handoff.locks, handoff.control):
        flags = fcntl.fcntl(fd, fcntl.F_GETFD)
        fcntl.fcntl(fd, fcntl.F_SETFD, flags | fcntl.FD_CLOEXEC)


def consume_handoff_environment(
    env: cabc.MutableMapping[str, str], handoff: lease_handoff.LeaseHandoff | None
) -> None:
    """Remove a consumed strict offer from the caller-owned environment.

    Parameters
    ----------
    env : MutableMapping[str, str]
        Adapter environment changed before compiler resolution or execution.
    handoff : lease_handoff.LeaseHandoff | None
        Successfully prepared offer, or no strict handoff to consume.

    Examples
    --------
    Given a prepared offer, remove its two strict variables while preserving
    the jobserver and ordinary configuration used by the compiler.
    """
    if handoff is not None:
        env.pop(LEASES, None)
        env.pop(CONTROL, None)
