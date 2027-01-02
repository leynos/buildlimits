"""Count what summary mode writes no record for.

In ``summary`` mode a quick placement is not traced and a ranking fallback or
report fault is not written. :class:`SummaryTotals` keeps their number, so one
periodic record can stand for them all. It holds counts only:
``metrics_gauges`` names the fields they are written as.

``journal_success.Summaries`` owns the one instance for a supervisor.
``supervisor_placement`` counts placements into it and
``supervisor_rank_routing`` counts ranking events.
:class:`~buildlimits.metrics_gauges.GaugeAccumulator` reads it into each
``gauges`` record, and ``metrics_pressure.GaugePublisher`` settles it once the
journal has accepted one. Settling starts the placement counts afresh. The
ranking totals are running figures that every later record repeats.

Only those three change it: ``supervisor_placement`` through
:meth:`SummaryTotals.note_placement`, ``supervisor_rank_routing`` through
:meth:`SummaryTotals.note_rank`, and the gauge publisher through
:meth:`SummaryTotals.settle`. All run on the supervisor's event loop. Status and
report readers only read.
"""

import dataclasses as dc
import enum


class RankEvent(enum.StrEnum):
    """The ranking events that are counted instead of written."""

    SHIM_RANK_FALLBACK = "shim_rank_fallback"
    RANK_REPORT_FAILURE = "rank_report_failure"


@dc.dataclass(slots=True)
class SummaryTotals:
    """Placements of the open interval and the running ranking totals.

    Attributes
    ----------
    scope_placements : int
        Quick successful placements in the interval that were not traced.
    scope_placement_seconds_max : float
        The longest of those placements.
    rank_totals : dict[RankEvent, int]
        The running total of each ranking event seen, in the order first seen;
        every later record repeats them.

    Examples
    --------
    >>> totals = SummaryTotals()
    >>> totals.note_placement(0.5)
    >>> totals.scope_placements
    1
    """

    scope_placements: int = 0
    scope_placement_seconds_max: float = 0.0
    rank_totals: dict[RankEvent, int] = dc.field(default_factory=dict)

    def note_placement(self, seconds: float) -> None:
        """Count one summarized placement.

        Parameters
        ----------
        seconds : float
            How long the successful placement took.
        """
        self.scope_placements += 1
        self.scope_placement_seconds_max = max(
            self.scope_placement_seconds_max, seconds
        )

    def note_rank(self, event: RankEvent, total: int) -> None:
        """Keep the running total that a ranking event carries.

        Parameters
        ----------
        event : RankEvent
            The event counted.
        total : int
            The running total it carries.
        """
        self.rank_totals[event] = total

    def settle(self) -> None:
        """Start a new interval once a record was delivered."""
        self.scope_placements = 0
        self.scope_placement_seconds_max = 0.0
