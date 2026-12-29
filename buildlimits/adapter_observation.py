"""Present admission observations without coupling scheduling to stderr.

One AdmissionProgress retains the supervisor position and retry notices for
the logical invocation. The adapter passes its writer here and supplies the
same clock to the scheduler and the retry loop.
"""

import dataclasses
import enum
import functools
import time
import typing as typ

from buildlimits.adapter_progress import ProgressEvent, render
from buildlimits.heartbeat import Heartbeat
from buildlimits.heartbeat_writer import Delivery, ProgressWriter

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.adapter_metrics import ProgressLoss
    from buildlimits.adapter_progress import Stage


_DEDUPLICATED_NOTICE_STAGES = frozenset({"busy", "restarting"})


class RendererExecution(enum.Enum):
    """Where presentation code may execute without owning admission."""

    CALLER = enum.auto()
    WORKER = enum.auto()


@dataclasses.dataclass(frozen=True, slots=True)
class Presentation:
    """Optional invocation diagnostics, independent of compiler inputs.

    For example, run(Invocation(["rustc"], True), observation=RunObservation())
    uses the built-in formatter with no output stream.
    """

    writer: ProgressWriter | None = None
    renderer: cabc.Callable[[ProgressEvent], str | None] | None = None


class ProgressPresenter:
    """Render observations and deduplicate accepted refusal notices.

    Busy and restarting notices remain retryable after a rejected writer offer.
    The presenter remembers either stage only after the writer accepts it.
    Deduplication belongs here because acceptance is a delivery result, not an
    admission fact. Keeping that small policy here avoids exposing writer
    outcomes to the scheduling state.
    """

    def __init__(
        self,
        writer: ProgressWriter | None = None,
        renderer: cabc.Callable[[ProgressEvent], str | None] | None = None,
        *,
        execution: RendererExecution | None = None,
    ) -> None:
        """Use bounded built-in formatting unless a callback is supplied.

        For example, ProgressPresenter(renderer=custom, execution=WORKER)
        isolates custom formatting on the bounded worker. The composition edge
        chooses execution explicitly. Direct supplied callbacks default to the
        worker; omitting a renderer retains caller-side built-in formatting.
        Worker callbacks run without a stream:
        None is silent and a returned line records NO_STREAM.

        Raises
        ------
        ValueError
            If caller execution is requested for a custom renderer.
        """
        if renderer is not None and execution is RendererExecution.CALLER:
            msg = "custom renderer requires worker execution"
            raise ValueError(msg)
        self.writer = writer if writer is not None else ProgressWriter(None)
        self.renderer = render if renderer is None else renderer
        self.execution = (
            execution
            if execution is not None
            else (
                RendererExecution.CALLER
                if renderer is None
                else RendererExecution.WORKER
            )
        )
        self.announced: set[Stage] = set()

    def present(self, event: ProgressEvent, *, notice: bool = False) -> None:
        """Deliver a pulse or one-time transition without changing the schedule."""
        repeated = (
            event.stage in _DEDUPLICATED_NOTICE_STAGES and event.stage in self.announced
        )
        if self.execution is RendererExecution.CALLER:
            if repeated:
                return
            result = self.writer.report(self.renderer(event), notice=notice)
        else:
            result = self.writer.render(
                functools.partial(self._render_observation, event, repeated=repeated),
                notice=notice,
            )
        if result is Delivery.ACCEPTED and event.stage in _DEDUPLICATED_NOTICE_STAGES:
            self.announced.add(event.stage)

    def _render_observation(
        self, event: ProgressEvent, *, repeated: bool
    ) -> str | None:
        """Observe accepted transitions, suppressing only repeated notice output.

        Returns
        -------
        str | None
            A line for the first notice, or no repeated line.
        """
        line = self.renderer(event)
        return None if repeated else line


class AdmissionProgress:
    """Bind admission facts and a notice policy to one invocation."""

    def __init__(
        self,
        label: str,
        interval: float,
        clock: cabc.Callable[[], float] = time.monotonic,
        *,
        presenter: ProgressPresenter | None = None,
    ) -> None:
        """Begin the waiting phase without assuming a queue position."""
        self.schedule = Heartbeat(label, interval, clock)
        self.presenter = presenter if presenter is not None else ProgressPresenter()

    def loss_view(self) -> ProgressLoss:
        """Return the invocation writer through its read-only loss contract.

        Returns
        -------
        ProgressLoss
            The summary source used by adapter metrics.
        """
        writer = self.presenter.writer
        return lambda: writer.loss_summary

    def report_queue(self, update: int | typ.Literal["busy", "restarting"]) -> None:
        """Record and present a supervisor position or retry refusal."""
        self.presenter.present(self.schedule.record_queue_event(update), notice=True)

    def report_admission(self, notice: str | None) -> None:
        """Report waiting time before starting the compiler phase."""
        report_transition(self, "admitted", notice)
        self.schedule.admitted()

    def pulse(
        self, waiting_for: str = "a compile slot", *, show_position: bool = True
    ) -> None:
        """Offer a due pulse without postponing a ready reply."""
        event = self.schedule.take_due_event(waiting_for, show_position=show_position)
        if event is not None:
            self.presenter.present(event)


def report_transition(
    beat: AdmissionProgress, stage: Stage, detail: str | None = None
) -> None:
    """Present a transition without updating scheduling state."""
    beat.presenter.present(beat.schedule.observe(stage, detail), notice=True)


def make_presenter(presentation: Presentation) -> ProgressPresenter:
    """Bind explicit execution at composition, e.g. custom runs on WORKER.

    Returns
    -------
    ProgressPresenter
        Presentation with the caller's writer and isolated custom callbacks.
    """
    execution = (
        RendererExecution.CALLER
        if presentation.renderer is None
        else RendererExecution.WORKER
    )
    return ProgressPresenter(
        presentation.writer, presentation.renderer, execution=execution
    )
