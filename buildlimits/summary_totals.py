"""Count what summary mode writes no record for, until ``gauges`` carries it.

In ``summary`` mode a quick placement is not traced and a ranking fallback or
report fault is not written. :class:`SummaryTotals` keeps their number, so one
periodic record can stand for them all.

``journal_success.Summaries`` owns the one instance for a supervisor.
``supervisor_placement`` counts placements into it and
``supervisor_rank_routing`` counts ranking events. ``metrics_pressure`` gives it
to :class:`~buildlimits.metrics_gauges.GaugeAccumulator`, which adds its fields
to each ``gauges`` record. Once the journal has accepted one, the accumulator
calls the ``on_written`` action that ``metrics_pressure`` gave it, which is
:meth:`SummaryTotals.settle`. Settling starts the placement counts afresh. The
ranking totals are running figures that every later record repeats.

Only those three change it: ``supervisor_placement`` through
:meth:`SummaryTotals.note_placement`, ``supervisor_rank_routing`` through
:meth:`SummaryTotals.note_rank`, and the publisher's ``on_written`` action
through :meth:`SummaryTotals.settle`. All run on the supervisor's event loop. Status and
report readers only read.
"""

import dataclasses as dc

from buildlimits.metrics_schema import MAX_COUNTER

RANK_TOTALS = {
    "shim_rank_fallback": "shim_rank_fallbacks",
    "rank_report_failure": "rank_report_failures",
}
"""The ranking events that are counted, and the running total each carries."""


@dc.dataclass(slots=True)
class SummaryTotals:
    """Placements of the open interval and the running ranking totals.

    Attributes
    ----------
    scope_placements : int
        Quick successful placements in the interval that were not traced.
    scope_placement_seconds_max : float
        The longest of those placements.
    rank_totals : dict[str, int]
        Running ranking totals; every later record repeats them.

    Examples
    --------
    >>> totals = SummaryTotals()
    >>> totals.note_placement(0.5)
    >>> totals.fields()["scope_placements"]
    1
    """

    scope_placements: int = 0
    scope_placement_seconds_max: float = 0.0
    rank_totals: dict[str, int] = dc.field(default_factory=dict)

    def note_placement(self, seconds: float) -> None:
        """Count one summarized placement.

        Parameters
        ----------
        seconds : float
            How long the successful placement took.
        """
        self.scope_placements = min(MAX_COUNTER, self.scope_placements + 1)
        self.scope_placement_seconds_max = max(
            self.scope_placement_seconds_max, seconds
        )

    def note_rank(self, event: str, total: int) -> None:
        """Keep the running total that a named ranking event carries.

        Parameters
        ----------
        event : str
            ``shim_rank_fallback`` or ``rank_report_failure``.
        total : int
            The running total the event carries.

        Raises
        ------
        ValueError
            If the event has no running total.
        """
        name = RANK_TOTALS.get(event)
        if name is None:
            msg = f"{event} is not a counted ranking event"
            raise ValueError(msg)
        self.rank_totals[name] = min(MAX_COUNTER, total)

    def fields(self) -> dict[str, object]:
        """Describe the totals for one ``gauges`` record.

        Returns
        -------
        dict[str, object]
            The ranking totals, and the placements when there were any.
        """
        fields: dict[str, object] = dict(self.rank_totals)
        if self.scope_placements:
            fields["scope_placements"] = self.scope_placements
            fields["scope_placement_seconds_max"] = self.scope_placement_seconds_max
        return fields

    def settle(self) -> None:
        """Start a new interval once a record was delivered."""
        self.scope_placements = 0
        self.scope_placement_seconds_max = 0.0
