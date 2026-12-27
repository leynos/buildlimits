"""Measure a non-nested adapter invocation without recording identifiers.

The adapter supplies the invocation clock and owns normal finalization.
A fatal signal may bypass that path, so the lifecycle observer can request
immediate emission before the adapter reproduces the signal.
"""

import contextlib
import typing as typ

from buildlimits.journal_native import JournalSink
from buildlimits.metrics import MAX_COUNTER, Metrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.heartbeat_writer import LossSummary
    from buildlimits.metrics import MetricsPort


class ProgressLoss(typ.Protocol):
    """Expose an immutable, lock-free view of progress delivery loss."""

    @property
    def dropped(self) -> int:
        """Number of progress lines the writer could not deliver."""

    @property
    def loss_summary(self) -> LossSummary:
        """Consistent total and dominant cause without taking the writer lock."""


class AdapterMetrics:
    """Measure one invocation and isolate emission from compiler behaviour.

    Parameters
    ----------
    clock : Callable[[], float]
        The heartbeat's monotonic clock.
    started : float
        The heartbeat's invocation start timestamp.
    metrics : MetricsPort | None
        Injected port; absent means a silent native journal emitter.
    progress_loss : ProgressLoss | None
        Narrow view of the progress writer's dropped-line count.

    Attributes
    ----------
    outcome : str
        The terminal outcome, initially ``supervisor_lost``.
    """

    def __init__(
        self,
        clock: cabc.Callable[[], float],
        started: float,
        metrics: MetricsPort | None = None,
        *,
        progress_loss: ProgressLoss | None = None,
    ) -> None:
        """Bind the clock and choose a silent adapter transport."""
        self._progress_loss = progress_loss
        self.clock = clock
        self.started = started
        self._sink = (
            JournalSink(identifier="build-limits-adapter") if metrics is None else None
        )
        self.trace_sink = self._sink
        self.metrics = (
            metrics
            if metrics is not None
            else Metrics(typ.cast("JournalSink", self._sink), source="adapter")
        )
        self.outcome = "supervisor_lost"
        self.attempts = 0
        self.busy_retries = 0
        self.restart_retries = 0
        self.admitted: float | None = None
        self._finished = False

    def attempted(self) -> None:
        """Count one connection attempt without retaining its destination."""
        self.attempts = min(MAX_COUNTER, self.attempts + 1)

    def retry_busy(self) -> None:
        """Count a fresh admission attempt after a bounded busy refusal."""
        self.busy_retries = min(MAX_COUNTER, self.busy_retries + 1)

    def retry_restart(self) -> None:
        """Count a fresh admission attempt after the supervisor went away."""
        self.restart_retries = min(MAX_COUNTER, self.restart_retries + 1)

    def admission(self, timestamp: float) -> None:
        """Record the first admission boundary.

        Parameters
        ----------
        timestamp : float
            The heartbeat's transition timestamp.
        """
        if self.admitted is None:
            self.admitted = timestamp

    def interrupted_by_signal(self) -> None:
        """Record and emit before signal delivery can terminate the process."""
        self.outcome = "interrupted"
        self.finish()

    def interrupted_by_keyboard(self) -> None:
        """Record interruption and leave emission to the unwinding caller."""
        self.outcome = "interrupted"

    def exempted(self) -> None:
        """Emit an outcome-only summary for a query that skipped admission."""
        with self._terminal_emission("exempt") as should_emit:
            if should_emit:
                with contextlib.suppress(Exception):
                    self.metrics.emit("adapter_finished", outcome=self.outcome)

    def finish(self) -> None:
        """Emit at most once, shielding exit status and signals from failures."""
        with self._terminal_emission() as should_emit:
            if should_emit:
                # Injected transports and clocks must be as harmless as the default.
                with contextlib.suppress(Exception):
                    now = self.clock()
                    admitted = self.admitted
                    loss_summary = (
                        None
                        if self._progress_loss is None
                        else self._progress_loss.loss_summary
                    )
                    loss_cause = (
                        None if loss_summary is None else loss_summary.dominant_cause
                    )
                    fields: dict[str, object] = {
                        "outcome": self.outcome,
                        "connection_attempts": self.attempts,
                        "busy_retries": self.busy_retries,
                        "progress_dropped": (
                            0
                            if loss_summary is None
                            else min(MAX_COUNTER, loss_summary.dropped)
                        ),
                        "restart_retries": self.restart_retries,
                        "wait_seconds": (
                            (now if admitted is None else admitted) - self.started
                        ),
                        "runtime_seconds": 0.0 if admitted is None else now - admitted,
                    }
                    if loss_cause is not None:
                        fields["progress_loss_cause"] = loss_cause.name.lower()
                    self.metrics.emit("adapter_finished", **fields)

    @contextlib.contextmanager
    def _terminal_emission(self, outcome: str | None = None) -> cabc.Generator[bool]:
        """Claim one terminal emission and close the owned transport.

        Parameters
        ----------
        outcome : str | None
            Optional outcome to set only when this call claims finalization.

        Yields
        ------
        bool
            Whether the caller owns the terminal emission.
        """
        if self._finished:
            yield False
            return
        self._finished = True
        if outcome is not None:
            self.outcome = outcome
        try:
            yield True
        finally:
            self._close_owned_sink()

    def _close_owned_sink(self) -> None:
        """Close only the journal transport created by this summary."""
        if self._sink is not None:
            with contextlib.suppress(Exception):
                self._sink.close()
