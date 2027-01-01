"""Assemble supervisor observation ports after resource owners are constructed.

This application boundary shares cached snapshots and fixed drain counters. It
never opens resources or changes admission, launch or shutdown decisions. The
gauge write is named at each call site --- :func:`sample` folds a reading,
:func:`publish_due` writes when the cadence permits, and :func:`publish_final`
writes the last interval before shutdown --- so a reader can see where records
come from.
"""

import dataclasses as dc
import functools
import typing as typ

from buildlimits.drain_metrics import DrainMetrics
from buildlimits.journal import Journal
from buildlimits.journal_priority import Priority
from buildlimits.listener_pressure import ListenerPressure
from buildlimits.metrics_pressure import (
    EventForwarder,
    GaugePublisher,
    Publication,
    supervisor_publisher,
)
from buildlimits.supervisor_label_setup import LabelMetrics, LabelSetup

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.config import SupervisorConfig
    from buildlimits.supervisor import Supervisor


@dc.dataclass(frozen=True, slots=True)
class ObservationPorts:
    """The supervisor's pressure policy and its periodic gauge publisher.

    Attributes
    ----------
    pressure : ListenerPressure
        Listener policy sharing the supervisor's observation port.
    gauges : GaugePublisher
        Snapshot publisher the tick, admission and shutdown paths drive.
    """

    pressure: ListenerPressure
    gauges: GaugePublisher


def configure(supervisor: Supervisor) -> ObservationPorts:
    """Wire one pressure port and one drain observer to existing collaborators.

    Parameters
    ----------
    supervisor : Supervisor
        Constructed admission, requester, group, server and loop owners.

    Returns
    -------
    ObservationPorts
        Listener policy and gauge publisher sharing the supervisor's port.
    """
    gauges = supervisor_publisher(supervisor, supervisor.metrics)
    supervisor.metrics = EventForwarder(supervisor.metrics)
    supervisor.requests.metrics = supervisor.metrics
    supervisor.server.metrics = supervisor.metrics
    # Recovery is the one owner whose port is set at construction and again
    # here: its per-transition emissions are the only record that a transaction
    # opened, stalled or gave up, so it must share whatever port the supervisor
    # ended up observing through rather than a default that discards.
    supervisor.recovery.metrics = supervisor.metrics
    pressure = ListenerPressure(
        supervisor.selector, supervisor.clock, metrics=supervisor.metrics
    )
    drain = DrainMetrics(supervisor.metrics)
    supervisor.groups.drain_metrics = drain
    supervisor.server.drain_metrics = drain
    supervisor.loop.drain_metrics = drain
    # A refused OOM ranking is journalled once but counted every time, so the
    # number of compiles that ran unranked stays visible after the first line.
    # The running count rides on each record; the priority table warns on the
    # first and once per OOM_REFUSAL_WARNING_EVERY, so a storm stays quiet.
    supervisor.groups.oom_ranker.failure_observer = lambda reason, count: (
        supervisor._metric(
            "oom_rank_failure", oom_rank_reason=reason, oom_rank_refusals=count
        )
    )
    return ObservationPorts(pressure=pressure, gauges=gauges)


def announce_admission(
    settings: SupervisorConfig, journal: cabc.Callable[[str], None]
) -> None:
    """Say what the supervisor is about to admit, and from which pool.

    Parameters
    ----------
    settings : SupervisorConfig
        The validated configuration.
    journal : Callable[[str], None]
        The journal writer.
    """
    backend = settings.pool_backend
    if backend == "guildmaster":
        backend = f"{backend} ({settings.device})"
    journal(
        f"admitting up to {settings.slots} compiler group(s) from "
        f"{backend}; cache mode {settings.cache_mode}"
    )


def label_setup(supervisor: Supervisor) -> LabelSetup | None:
    """Project only ranking and label resources from the application owner.

    Parameters
    ----------
    supervisor : Supervisor
        The application owner to project from.

    Returns
    -------
    LabelSetup | None
        Explicit composition inputs, or no cached label policy.
    """
    if supervisor.settings.cache_mode != "sccache":
        return None
    return LabelSetup(
        supervisor.settings.socket_path.parent,
        supervisor.settings.compiler_oom_score_adj,
        supervisor.groups.process_id,
        supervisor.groups.oom_ranker,
        _rank_emitter(supervisor),
        functools.partial(Journal().write, priority=Priority.WARNING),
    )


def _rank_emitter(supervisor: Supervisor) -> cabc.Callable[..., None]:
    """Choose where ranking fallbacks and report faults are recorded.

    Returns
    -------
    Callable[..., None]
        One record per observation, or in summary mode a count on ``gauges``.
    """
    if supervisor.settings.journal_success_records == "each":
        return LabelMetrics(supervisor.metrics, supervisor.admission.counts).emit

    def note(event: str, **fields: object) -> None:
        """Count through the publisher, which is built after the label policy."""
        supervisor.gauges.accumulator.note_rank(event, **fields)

    return note


def sample(supervisor: Supervisor, now: float) -> bool:
    """Fold the current supervisor sample into the open interval.

    Parameters
    ----------
    supervisor : Supervisor
        Supervisor whose cached state is sampled.
    now : float
        Monotonic seconds shared with the periodic service polls.

    Returns
    -------
    bool
        True if the sampler completed without raising. The publisher still
        decides whether the endpoint was available and publication is due.

    Notes
    -----
    Sampling is best-effort. An escaping exception would count as a control
    fault in the drain loop, so a persistent telemetry fault could otherwise
    affect admission.
    """
    with supervisor.requests.observe("gauge_sample"):
        supervisor.gauges.sample(now)
        return True
    return False


def publish_due(supervisor: Supervisor, now: float) -> Publication:
    """Write a ``gauges`` record when the cadence says one is due.

    Parameters
    ----------
    supervisor : Supervisor
        Supervisor whose open interval may be published.
    now : float
        Monotonic seconds at which the attempt runs.

    Returns
    -------
    Publication
        What the attempt achieved; an escaping fault reports
        :attr:`~buildlimits.metrics_pressure.Publication.SUPPRESSED`.
    """
    return _publish(
        supervisor, "periodic_gauges", lambda: supervisor.gauges.publish(now)
    )


def publish_final(supervisor: Supervisor) -> Publication:
    """Write the last interval before the terminal record.

    Parameters
    ----------
    supervisor : Supervisor
        Supervisor whose remaining interval is published.

    Returns
    -------
    Publication
        What the forced attempt achieved; the caller reports it without
        letting it change the process exit status.

    Notes
    -----
    The last record is best-effort. A refusing transport must not change how
    the process exits, which is why the outcome is returned rather than raised.
    The interval is sampled at this instant first, because a record may only
    close on a reading taken at its endpoint.
    """

    def close_interval() -> Publication:
        """Sample the endpoint before publishing.

        Returns
        -------
        Publication
            The forced publication outcome.
        """
        now = supervisor.clock()
        supervisor.gauges.sample(now)
        return supervisor.gauges.publish(now, force=True)

    return _publish(supervisor, "final_gauges", close_interval)


def before_effects(supervisor: Supervisor) -> Publication:
    """Observe committed transitions without interrupting their ownership effects.

    Admission already changed its ledger. Even when the clock fails, effects
    such as returning a delivered grant must still run.

    Parameters
    ----------
    supervisor : Supervisor
        Owner of the committed ledger and publication sinks.

    Returns
    -------
    Publication
        The attempted publication or SUPPRESSED on observation failure.
    """

    def observe_transition() -> Publication:
        """Sample the committed transition before any blocking effect.

        Returns
        -------
        Publication
            The periodic publication outcome.
        """
        now = supervisor.clock()
        return (
            publish_due(supervisor, now)
            if sample(supervisor, now)
            else Publication.SUPPRESSED
        )

    return _publish(supervisor, "before_effects", observe_transition)


def _publish(
    supervisor: Supervisor, operation: str, attempt: cabc.Callable[[], Publication]
) -> Publication:
    """Preserve the publication outcome across the observation guard.

    Returns
    -------
    Publication
        SUPPRESSED if observation failed, otherwise the publisher result.
    """
    with supervisor.requests.observe(operation):
        return attempt()
    return Publication.SUPPRESSED
