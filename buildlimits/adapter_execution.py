"""Apply ordinary retry or strict one-shot policy to one adapter invocation.

Use ``run`` for bounded busy and restart retries, and ``run_strict_once`` for a
single leased request. Both functions share one request context and terminal
summary. ``StrictExecutionOptions`` groups the strict control right and metric
port. ``adapter.py`` supplies the physical request callback;
``adapter_retry`` owns ordinary retry scheduling and backoff.
"""

import dataclasses as dc
import functools
import typing as typ

from buildlimits.adapter_connection import BusyError, RestartingError
from buildlimits.adapter_invocation import AdmissionAttempt, Invocation
from buildlimits.adapter_metrics import AdapterMetrics
from buildlimits.adapter_retry import retry_request as _retry_request
from buildlimits.adapter_signals import _reproduce, observe_signals
from buildlimits.heartbeat import (
    Heartbeat,
    crate_label,
    heartbeat_seconds,
    positive_seconds,
)
from buildlimits.timing import SYSTEM_RETRY_WAIT, RetryWait

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.metrics import MetricsPort
    from buildlimits.protocol import Exit

DEFAULT_UNAVAILABLE_SECONDS = 300.0


@dc.dataclass(frozen=True, slots=True)
class RequestContext:
    """Values shared across physical attempts of one adapter invocation.

    Attributes
    ----------
    heartbeat : Heartbeat
        Label and clock shared by the wire exchange and progress records.
    attempt : AdmissionAttempt
        Deadline and terminal summary shared by this invocation's attempts.
    custody_control : int | None
        Separate strict custody right, outside the immutable invocation data.
    """

    heartbeat: Heartbeat
    attempt: AdmissionAttempt
    custody_control: int | None


@dc.dataclass(frozen=True, slots=True)
class StrictExecutionOptions:
    """Strict-only inputs that travel together into the one-shot policy.

    Attributes
    ----------
    control : int
        Validated custody socket, transferred after compiler target rights.
    metrics : MetricsPort | None
        Optional output for the adapter's bounded terminal record.
    """

    control: int
    metrics: MetricsPort | None


def _request_context(
    invocation: Invocation,
    *,
    clock: cabc.Callable[[], float],
    metrics: MetricsPort | None,
    control: int | None = None,
) -> RequestContext:
    """Create the heartbeat, deadline and terminal observer for one request.

    Parameters
    ----------
    invocation : Invocation
        Compiler argv, effective environment and cache policy.
    clock : Callable[[], float]
        Monotonic time shared by heartbeats, retries and terminal metrics.
    metrics : MetricsPort | None
        Optional output for the adapter's bounded terminal record.
    control : int | None
        Strict custody socket, transferred after compiler target rights.

    Returns
    -------
    RequestContext
        Shared heartbeat, attempt summary and optional custody control.
    """
    env = invocation.env
    heartbeat = Heartbeat(
        crate_label(invocation.argv), heartbeat_seconds(env), clock=clock
    )
    unavailable = positive_seconds(
        env, ("BUILD_LIMITS_UNAVAILABLE_SECS",), DEFAULT_UNAVAILABLE_SECONDS
    )
    summary = AdapterMetrics(clock, heartbeat.phase_started, metrics)
    attempt = AdmissionAttempt(heartbeat.clock() + unavailable, summary)
    return RequestContext(heartbeat, attempt, control)


def _finish_invocation(summary: AdapterMetrics, action: cabc.Callable[[], Exit]) -> int:
    """Run one policy action with shared signal and summary finalization.

    Parameters
    ----------
    summary : AdapterMetrics
        Terminal observer finalized after the action.
    action : Callable[[], Exit]
        Explicit retry or strict one-shot policy.

    Returns
    -------
    int
        Reproduced compiler exit status.

    Raises
    ------
    KeyboardInterrupt
        If the interpreter interrupts the invocation.
    """
    try:
        with observe_signals(summary.interrupted):
            exit_ = action()
            summary.finish()
            return _reproduce(exit_)
    except KeyboardInterrupt:
        summary.interrupted()
        raise
    finally:
        summary.finish()


def run(
    invocation: Invocation,
    *,
    retry: RetryWait,
    metrics: MetricsPort | None,
    request_once: cabc.Callable[[Invocation, RequestContext], Exit],
) -> int:
    """Apply bounded ordinary retries and set their terminal outcomes.

    Parameters
    ----------
    invocation : Invocation
        Compiler argv, effective environment and cache policy.
    retry : RetryWait
        Clock and bounded backoff policy for ordinary admission.
    metrics : MetricsPort | None
        Optional output for the adapter's bounded terminal record.
    request_once : Callable[[Invocation, RequestContext], Exit]
        Physical request boundary, supplied by the adapter entry module.

    Returns
    -------
    int
        Reproduced compiler exit status.

    """
    context = _request_context(invocation, clock=retry.clock.now, metrics=metrics)
    request = functools.partial(request_once, invocation, context)

    def retrying() -> Exit:
        """Apply retries and record the ordinary policy's terminal result.

        Returns
        -------
        Exit
            Compiler exit reported by the supervisor.

        Raises
        ------
        BusyError
            If the retry loop returns a busy refusal without another attempt.
        """
        try:
            result = _retry_request(request, context.heartbeat, context.attempt, retry)
        except BusyError:
            context.attempt.summary.outcome = "refused"
            raise
        context.attempt.summary.outcome = "completed"
        return result

    return _finish_invocation(context.attempt.summary, retrying)


def run_strict_once(
    invocation: Invocation,
    *,
    options: StrictExecutionOptions,
    request_once: cabc.Callable[[Invocation, RequestContext], Exit],
    clock: cabc.Callable[[], float] = SYSTEM_RETRY_WAIT.clock.now,
) -> int:
    """Apply one strict request and set its terminal outcomes.

    Parameters
    ----------
    invocation : Invocation
        Compiler argv, effective environment and cache policy.
    options : StrictExecutionOptions
        Control right and optional terminal summary port for this lease.
    request_once : Callable[[Invocation, RequestContext], Exit]
        Physical request boundary, supplied by the adapter entry module.
    clock : Callable[[], float]
        Monotonic clock used by the one-shot request and terminal summary.

    Returns
    -------
    int
        Reproduced compiler exit status.

    """
    context = _request_context(
        invocation,
        clock=clock,
        metrics=options.metrics,
        control=options.control,
    )
    request = functools.partial(request_once, invocation, context)

    def one_shot() -> Exit:
        """Make one strict request and label any pre-admission refusal.

        Returns
        -------
        Exit
            Compiler exit reported by the supervisor.

        Raises
        ------
        BusyError
            If descriptor pressure refuses the request before recording.
        RestartingError
            If the supervisor restarts before recording or admission.
        """
        try:
            result = request()
        except BusyError:
            context.attempt.summary.outcome = "busy_refused"
            raise
        except RestartingError as error:
            context.attempt.summary.outcome = "restarting"
            context.attempt.summary.finish(failure_category=error.failure_category)
            raise
        context.attempt.summary.outcome = "completed"
        return result

    return _finish_invocation(context.attempt.summary, one_shot)
