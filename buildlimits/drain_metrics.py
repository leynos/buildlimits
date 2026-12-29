"""Emit drain and settlement metrics and journal records.

When :mod:`buildlimits.server_drain` applies a decision, :func:`record_load_state`
tracks whether cache load is known and :func:`record_settlement` reports
changes to the waiting groups. :mod:`buildlimits.server_release` defines
``SettleStarts`` and decides when a surplus has settled. This module makes no
release decisions. It suppresses sink failures so that a broken journal or
metrics sink cannot prevent a token return.
"""

import contextlib
import typing as typ

from buildlimits.cache_backend import LiveCacheWorkError
from buildlimits.drain_summary import SuccessSummary
from buildlimits.journal_priority import Priority
from buildlimits.metrics import (
    MAX_COUNTER,
    VOCABULARIES,
    Metrics,
    MetricsPort,
    gauge_fields,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits import admission_state, drain_ports, server_drain, server_release


class DrainMetrics:
    """Count bounded attempts, faults and operation-level recoveries.

    Parameters
    ----------
    port : MetricsPort | None
        Failure-isolated observer; absent discards observations. It receives no
        request or group identity.
    summary : SuccessSummary | None
        Decides which success records are worth writing; absent summarizes
        repeated successes on the monotonic clock.

    Notes
    -----
    Failures, pending live work and recoveries are always recorded. A success
    is recorded when it changes the operation's last recorded state, or when
    :class:`~buildlimits.drain_summary.SuccessSummary` says its interval has
    passed since that operation's last success record.
    """

    def __init__(
        self,
        port: MetricsPort | None = None,
        *,
        summary: SuccessSummary | None = None,
    ) -> None:
        """Reset one counter per fixed drain operation for this lifetime."""
        self._port = port if port is not None else Metrics()
        self._summary = summary if summary is not None else SuccessSummary()
        self._attempts = dict.fromkeys(VOCABULARIES["drain_operation"], 0)
        self._failures = self._attempts.copy()
        self._recoveries = self._attempts.copy()
        self._faulted = dict.fromkeys(self._attempts, False)

    def call[T](
        self,
        operation: str,
        action: cabc.Callable[[], T],
        *,
        pending: cabc.Callable[[T], bool] | None = None,
    ) -> T:
        """Execute once, report a fixed outcome, and preserve errors unchanged.

        Parameters
        ----------
        operation : str
            One of the fixed drain operations; unknown operations execute
            without allocating observer state or emitting a label.
        action : Callable[[], T]
            Existing control or probe operation.
        pending : Callable[[T], bool] | None
            Classifies successful live-work results; never changes the result.

        Returns
        -------
        T
            The original action result.

        Notes
        -----
        Action exceptions propagate unchanged.
        """
        if operation not in self._attempts:
            return action()
        self._increment(self._attempts, operation)
        try:
            result = action()
        except Exception as error:
            self._failed(operation, error)
            raise
        self._succeeded(operation, result, pending)
        return result

    def control_cycle(self, action: cabc.Callable[[], None]) -> None:
        """Observe faults and full-cycle recovery without healthy-loop spam.

        Parameters
        ----------
        action : Callable[[], None]
            A complete selector, dispatch and tick cycle.

        Notes
        -----
        Action exceptions propagate unchanged.
        """
        if self._faulted["control_loop"]:
            self.call("control_loop", action)
            return
        try:
            action()
        except Exception as error:
            self._increment(self._attempts, "control_loop")
            self._failed("control_loop", error)
            raise

    def _failed(self, operation: str, error: Exception) -> None:
        """Classify live work separately from an actual control or probe fault."""
        if isinstance(error, LiveCacheWorkError):
            self._record(operation, "pending", "live_work")
            return
        self._increment(self._failures, operation)
        self._faulted[operation] = True
        reason = "os_error" if isinstance(error, OSError) else "control_error"
        self._record(operation, "failed", reason)

    def _succeeded[T](
        self,
        operation: str,
        result: T,
        pending: cabc.Callable[[T], bool] | None,
    ) -> None:
        """Observe successful work without letting classifier failures escape."""
        with contextlib.suppress(Exception):
            if pending is not None and pending(result):
                self._record(operation, "pending", "live_work")
                return
            state = "completed"
            if self._faulted[operation]:
                self._increment(self._recoveries, operation)
                self._faulted[operation] = False
                state = "recovered"
            self._record(operation, state, "none")

    @staticmethod
    def _increment(counters: dict[str, int], operation: str) -> None:
        """Saturate a fixed operation counter without wrapping."""
        counters[operation] = min(MAX_COUNTER, counters[operation] + 1)

    def _record(self, operation: str, state: str, reason: str) -> None:
        """Drop observation failures without retaining exception text.

        The summary remembers only records the port accepted, so a lost
        emission leaves the next identical success looking like a state change
        and it is written again. Recording first would let one lost emission
        silence the operation for a whole summary interval with no signal, and
        an exception is not the only way to lose one: the production port
        absorbs failure and reports it instead, so the port's answer decides
        whether the summary may remember the record.
        """
        with contextlib.suppress(Exception):
            if self._summary.is_repeat(operation, state):
                return
            accepted = self._port.emit(
                "drain_progress",
                drain_operation=operation,
                drain_state=state,
                drain_reason=reason,
                drain_attempts=self._attempts[operation],
                drain_failures=self._failures[operation],
                drain_recoveries=self._recoveries[operation],
            )
            if accepted:
                self._summary.recorded(operation, state)


def record_load_state(
    metrics: MetricsPort,
    counts: cabc.Callable[[], admission_state.Counts],
    state: server_drain.DrainState,
    *,
    unknown: bool,
) -> None:
    """Emit one transition per change in server-load readability.

    Parameters
    ----------
    metrics : MetricsPort
        The failure-isolated event sink.
    counts : Callable[[], admission_state.Counts]
        Reads the admission gauges only when the state changes.
    state : server_drain.DrainState
        The drain bookkeeping that remembers the last reading.
    unknown : bool
        Whether the latest cache reading failed.
    """
    if unknown != state.load_unknown:
        state.load_unknown = unknown
        with contextlib.suppress(Exception):
            metrics.emit(
                "cache_load_unknown",
                **gauge_fields(counts()),
                load_unknown=unknown,
            )


def record_settlement(
    ports: drain_ports.DrainCommandPorts,
    previous: server_release.SettleStarts,
    *,
    now: float,
    decision: server_drain.DrainDecision | None = None,
) -> float:
    """Count changed groups once per operation and return the longest release wait.

    A missing decision interrupts every wait. Count a restart when the old
    evidence expires, so no group identities survive a failed probe.

    Parameters
    ----------
    ports : drain_ports.DrainCommandPorts
        The existing diagnostic sinks and configured cache name.
    previous : server_release.SettleStarts
        The waits before this reading.
    now : float
        The monotonic instant of the probe.
    decision : server_drain.DrainDecision | None
        The new selection, absent on a probe failure.

    Returns
    -------
    float
        Longest wait among released groups, zero for an immediate release.
    """
    prepared = prepare_settlement(previous, now=now, decision=decision)
    record_prepared_settlement(ports, prepared)
    return prepared.elapsed


class Settlement(typ.NamedTuple):
    """Prepared transition values, computed before committing a release."""

    current: int
    elapsed: float
    transitions: tuple[_Transition, ...]


def prepare_settlement(
    previous: server_release.SettleStarts,
    *,
    now: float,
    decision: server_drain.DrainDecision | None = None,
) -> Settlement:
    """Compute transitions without emitting them or changing settlement state.

    Returns
    -------
    Settlement
        Aggregate operations and elapsed duration ready for committed reporting.
    """
    waiting = decision.settling if decision else {}
    released = {group.group_id for group in decision.releases} if decision else set()
    ended = previous.keys() - waiting.keys()
    reset = ended - released
    completed = ended & released
    elapsed = max((now - previous[key] for key in completed), default=0.0)
    started = len(waiting.keys() - previous.keys())
    interrupted = max((now - previous[key] for key in reset), default=0.0)
    reason = "failed" if decision is None else "unselected"
    transitions = (
        _Transition("settle_started", started, 0.0, "selected"),
        _Transition("settle_restarted", len(reset), interrupted, reason),
    )
    if decision is not None:
        transitions += (
            _Transition(
                "settle_released", len(completed), elapsed, decision.release_reason
            ),
        )
    return Settlement(len(waiting), elapsed, transitions)


def record_prepared_settlement(
    ports: drain_ports.DrainCommandPorts, prepared: Settlement
) -> None:
    """Deliver prepared transitions after the corresponding release commits."""
    for transition in prepared.transitions:
        _settle_event(ports, prepared.current, transition)


class _Transition(typ.NamedTuple):
    """One aggregate change shared by the settlement metric and journal."""

    operation: str
    count: int
    elapsed: float
    reason: str


def _settle_event(
    ports: drain_ports.DrainCommandPorts,
    current: int,
    change: _Transition,
) -> None:
    """Keep both sinks independent and quiet on unchanged readings."""
    operation, count, elapsed, reason = change
    if count == 0:
        return
    with contextlib.suppress(Exception):
        ports.metrics.emit(
            "server_drain_settle",
            **{operation: count},
            settle_seconds=elapsed,
            settling=current,
            settle_reason=reason,
        )
    with contextlib.suppress(Exception):
        cache = ascii(ports.cache_name[:32])[1:-1]
        ports.journal.write(
            f"{operation} cache_name={cache} groups={count} "
            f"elapsed_seconds={elapsed:.3f} settling={current} reason={reason}",
            priority=Priority.INFO,
        )


def deliver(action: cabc.Callable[[], object]) -> bool:
    """Isolate a diagnostic sink, returning False if it rejects delivery.

    For example, a closed journal returns False without changing admission.
    Formatting and policy evaluation must precede this boundary.

    Returns
    -------
    bool
        Whether the sink completed delivery.
    """
    try:
        result = action()
    except Exception:  # ruff: ignore[catch-exception-or-base-exception] - injected sinks cannot lose pending token effects.
        return False
    return result is not False


def record_release(
    ports: drain_ports.DrainCommandPorts,
    fields: dict[str, int | float | str | bool],
    line: str,
) -> None:
    """Deliver prepared release observations through independent sink boundaries.

    For example, a rejected metric still permits the journal delivery.
    """
    deliver(lambda: ports.metrics.emit("server_drain_released", **fields))
    deliver(lambda: ports.journal.write(line, priority=Priority.NOTICE))
