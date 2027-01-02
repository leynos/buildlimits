"""Decide which successful operations are summarized rather than written.

A healthy host writes one record for each scope placement, quiet-point
decision and store write. No reader needs them one by one, so by default they
are counted and reported once a period. Anything else --- a failure, a
refusal, a retry or a slow operation --- keeps its own record.

Every such decision is made here, from plain values. The callers that hold the
observations ask; none of them reads the setting or knows the threshold.

Examples
--------
``journal_success_records = "each"`` restores the individual records.
"""

import dataclasses as dc
import typing as typ

from buildlimits.summary_totals import RANK_TOTALS, SummaryTotals

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.config import SupervisorConfig

MODES = ("summary", "each")
SLOW_SECONDS = 1.0
"""A successful operation at least this long keeps its own record."""


@dc.dataclass(frozen=True, slots=True)
class JournalPolicy:
    """Say what is summarized, built once from the setting.

    Attributes
    ----------
    summarizes : bool
        Whether routine successes are counted rather than written one by one.
        Quiet-point decisions have nothing else to decide on.

    Examples
    --------
    >>> JournalPolicy.from_setting("summary").summarizes_store("none", 0, 0.0)
    True
    >>> JournalPolicy.from_setting("each").summarizes_store("none", 0, 0.0)
    False
    """

    summarizes: bool

    @classmethod
    def from_setting(cls, mode: str) -> JournalPolicy:
        """Read a validated ``journal_success_records`` value.

        Returns
        -------
        JournalPolicy
            The policy for that mode.
        """
        return cls(summarizes=mode == "summary")

    @staticmethod
    def is_slow(seconds: float) -> bool:
        """Say whether an operation took long enough to be reported with it.

        Returns
        -------
        bool
            Whether it reached the threshold.
        """
        return seconds >= SLOW_SECONDS

    @classmethod
    def keeps_apart(cls, reason: str, discarded: int, seconds: float) -> bool:
        """Say whether a store result must not share a record, in either mode.

        Returns
        -------
        bool
            Whether it is a clean success that was slow.
        """
        return reason == "none" and not discarded and cls.is_slow(seconds)

    def summarizes_placement(
        self, outcome: str, stop_mode: str, elapsed: float
    ) -> bool:
        """Say whether a scope placement is only counted.

        Returns
        -------
        bool
            Whether a quick admission outside a stop is summarized.
        """
        is_routine = (outcome, stop_mode) == ("admitted", "none")
        return self.summarizes and is_routine and not self.is_slow(elapsed)

    def summarizes_store(self, reason: str, discarded: int, seconds: float) -> bool:
        """Say whether a store result is only summed.

        Returns
        -------
        bool
            Whether a clean, quick result is summarized.
        """
        is_clean = reason == "none" and not discarded
        return self.summarizes and is_clean and not self.is_slow(seconds)

    def summarizes_rank(self, event: str) -> bool:
        """Say whether a ranking event is only counted.

        Returns
        -------
        bool
            Whether the event has a running total that can stand for it.
        """
        return self.summarizes and event in RANK_TOTALS


EVERY_RECORD = JournalPolicy(summarizes=False)
"""The policy that writes each record, as ``each`` asks."""


@dc.dataclass(frozen=True, slots=True)
class Summaries:
    """The supervisor's one policy and the totals it counts into.

    Attributes
    ----------
    policy : JournalPolicy
        Injected wherever a record may be summarized.
    totals : SummaryTotals
        What the next ``gauges`` record carries instead.
    """

    policy: JournalPolicy
    totals: SummaryTotals = dc.field(default_factory=SummaryTotals)

    @classmethod
    def from_setting(cls, mode: str) -> Summaries:
        """Start a supervisor's lifetime from its ``journal_success_records``.

        Returns
        -------
        Summaries
            The policy and empty totals.
        """
        return cls(JournalPolicy.from_setting(mode))


def journal_rules() -> tuple[tuple[cabc.Callable[[SupervisorConfig], bool], str], ...]:
    """Return the validation rules for the journal settings.

    Returns
    -------
    tuple[tuple[Callable[[SupervisorConfig], bool], str], ...]
        The rules and the message each reports when it fails.
    """
    return (
        (
            lambda config: config.journal_success_records in MODES,
            f"journal_success_records must be one of {', '.join(MODES)}",
        ),
    )
