"""The optional collaborators an enabled outcome shell accepts.

A shell built by ``build_shell`` takes every port it owns from the composition
root. A test that wants to drive one resource boundary — the store writer, the
statistics child, the server probe or the wall clock — supplies that one and
leaves the rest to their defaults. Naming the seams here keeps that keyword set
beside the shell it configures rather than inside its constructor.
"""

import dataclasses as dc
import typing as typ

from buildlimits.journal_success import EVERY_RECORD
from buildlimits.request_labels import NO_LABELS

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt

    from buildlimits.journal_success import JournalPolicy
    from buildlimits.nonblocking_child import ChildReaper
    from buildlimits.outcome_period_summary import PeriodSummary
    from buildlimits.outcome_ports import (
        OutcomeStorePort,
        ServerProcessPort,
        StatisticsPort,
    )
    from buildlimits.request_labels import LabelSource


def _unheard(_line: str) -> None:
    """Drop a warning for a shell that was given nowhere to send it."""


@dc.dataclass(slots=True)
class OutcomeDependencies:
    """Optional collaborators used to test the shell's resource boundaries.

    Attributes
    ----------
    environment : Mapping[str, str] | None
        Process environment the store path and statistics child read.
    writer : OutcomeStorePort | None
        Store writer, or the one the shell builds from the settings.
    statistics : StatisticsPort | None
        Statistics child, or the managed server's own.
    server : ServerProcessPort | None
        Managed-server probe, or the one the shell builds.
    reaper : ChildReaper | None
        Helper reaper, or a fresh one owned by the shell.
    wall_clock : Callable[[], datetime] | None
        Wall clock that stamps every event the shell emits, or the system UTC
        clock. The recorder reads it for a reading's label time, so a test can
        prove which moment a row carries.
    supervisor_generation : str | None
        Names the clock domain and attempt namespace of this supervisor
        process. Production mints a random token once per process start; a
        test injects a fixed one so its rows are reproducible.
    labels : LabelSource
        The source the supervisor's groups use, so the shell reports its
        fallback counts. Defaults to one that never labels.
    warn : Callable[[str], None]
        Takes the shell's shutdown warnings. ``build_shell`` passes the
        journal's warning writer; a shell given none drops them.
    policy : JournalPolicy
        What the journal summarizes. ``build_shell`` passes the supervisor's; a
        shell given none writes every record.
    summary : PeriodSummary | None
        Holds what is counted until its minute, or a new one.
    """

    environment: cabc.Mapping[str, str] | None = None
    writer: OutcomeStorePort | None = None
    statistics: StatisticsPort | None = None
    server: ServerProcessPort | None = None
    reaper: ChildReaper | None = None
    wall_clock: cabc.Callable[[], dt.datetime] | None = None
    supervisor_generation: str | None = None
    labels: LabelSource = NO_LABELS
    warn: cabc.Callable[[str], None] = _unheard
    policy: JournalPolicy = EVERY_RECORD
    summary: PeriodSummary | None = None
