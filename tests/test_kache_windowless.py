"""A kache host never reads sccache: every request is labelled or withheld."""

import typing as typ
from pathlib import Path

from differential_trace_test_helpers import cached_entry
from labelled_launch_support import closed_rows, launch_and_end
from outcome_shell_test_support import (
    OutcomeWorldOptions,
    PendingStatistics,
    make_outcome_world,
)

from buildlimits.kache_file import OSFileReader
from buildlimits.kache_labels import EVENTS_FILE, KacheLabels
from buildlimits.outcome_request_label import KacheEvidence

if typ.TYPE_CHECKING:
    from buildlimits.supervisor_outcomes import OutcomeShell


def _kache_world(tmp_path: Path, statistics: PendingStatistics) -> typ.Any:  # ruff: ignore[any-type] - the shell's test world.
    """Build a recording shell whose supervisor runs in kache mode."""
    return make_outcome_world(
        tmp_path,
        OutcomeWorldOptions(
            statistics_port=statistics,
            cache_mode="kache",
            labels=KacheLabels(tmp_path / EVENTS_FILE, reader=OSFileReader()),
        ),
    )


def test_the_shell_never_reads_sccache_while_labelling_kache(tmp_path: Path) -> None:
    """No baseline, gate or reading is attempted, however long the host runs."""
    statistics = PendingStatistics()
    shell = typ.cast("OutcomeShell", _kache_world(tmp_path, statistics).shell)
    for second in range(0, 600, 5):
        shell.on_tick(float(second))
    assert not statistics.starts, "no sccache statistics query was started"


def test_a_request_with_no_event_is_withheld_not_windowed(tmp_path: Path) -> None:
    """A launch kache never logged closes under a reason, with no counter window."""
    statistics = PendingStatistics()
    world = _kache_world(tmp_path, statistics)
    evidence = KacheEvidence(exit="ok", verdict="kache_evidence_missing")
    shell = launch_and_end(world, cached_entry(), evidence)
    rows = closed_rows(world, shell)
    assert not statistics.starts, "the request never needed a reading"
    assert [(r.outcome, r.outcome_reason) for r in rows] == [
        ("unattributed", "kache_evidence_missing")
    ], "it is withheld under the closed reason"


def test_tick_uses_the_injected_source_after_supervisor_view_changes(
    tmp_path: Path,
) -> None:
    """The shell's sampling policy comes from its injected label dependency."""
    from buildlimits.request_labels import NO_LABELS

    statistics = PendingStatistics()
    world = _kache_world(tmp_path, statistics)
    world.supervisor.groups.labels = NO_LABELS
    shell = typ.cast("OutcomeShell", world.shell)
    for second in range(0, 60, 5):
        shell.on_tick(float(second))
    assert not statistics.starts, "an unrelated supervisor view cannot enable sampling"
