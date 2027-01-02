"""What the writer finishes, fails or takes too long over reaches the journal."""

import time
import typing as typ
from types import SimpleNamespace
from unittest import mock

import pytest
from conftest import RecordingSink
from outcome_result_waits import wait_for_results
from outcome_shell_test_support import (
    FakeWriter,
    OutcomeWorldOptions,
    RecordingMetrics,
    make_outcome_world,
)
from outcome_store_clock import FIXED_NOW
from outcome_store_fault_helpers import stalled_append
from outcome_store_helpers import close_writer, wait_for_salt
from outcome_test_helpers import window_summary

from buildlimits import outcome_store, outcome_store_state
from buildlimits.config import SupervisorConfig
from buildlimits.journal_success import SLOW_SECONDS, JournalPolicy
from buildlimits.metrics import Metrics
from buildlimits.outcome_period_summary import PeriodSummary
from buildlimits.outcome_ports import StoreResult
from buildlimits.outcome_store import StoreWriter
from buildlimits.outcome_telemetry import OutcomeTelemetry
from buildlimits.supervisor_outcome_setup import OUTCOME_CLOSE_SECONDS
from buildlimits.supervisor_outcomes import OutcomeDependencies, OutcomeShell
from buildlimits.timing import Clock

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from outcome_shell_test_support import OutcomeWorld

    from buildlimits.supervisor import Supervisor
    from buildlimits.tracing import JournalTracer


def _writer(path: Path, now: list[float] | None = None) -> StoreWriter:
    """Start a writer and wait until it accepts rows."""
    clock = time.monotonic if now is None else lambda: now[0]
    writer = StoreWriter(
        path,
        wall_clock=lambda: FIXED_NOW,
        monotonic_clock=clock,
        keep_apart=JournalPolicy.keeps_apart,
    )
    wait_for_salt(writer)
    wait_for_results(writer, operation="compact", reason="none")
    return writer


def _stores(world: OutcomeWorld, reason: str) -> list[dict[str, object]]:
    """Return the store records written with ``reason``."""
    return [
        fields
        for event, fields in world.metrics.events
        if event == "outcome_store" and fields["store_reason"] == reason
    ]


def _world(tmp_path: Path, writer: StoreWriter) -> OutcomeWorld:
    """Build a summarizing shell over a real writer."""
    return make_outcome_world(
        tmp_path, OutcomeWorldOptions(writer=writer, record_mode="summary")
    )


@pytest.fixture
def stopping(tmp_path: Path) -> cabc.Iterator[tuple[StoreWriter, OutcomeWorld]]:
    """Give a ready writer and the summarizing shell that drains it.

    Yields
    ------
    tuple[StoreWriter, OutcomeWorld]
        The writer, which is closed however the test ends, and its shell.
    """
    writer = _writer(tmp_path / "cache-outcomes.jsonl")
    try:
        yield writer, _world(tmp_path, writer)
    finally:
        close_writer(writer)


def _refuse_appends() -> mock._patch:
    """Make every row write fail."""
    return mock.patch.object(
        outcome_store_state, "append_line", side_effect=OSError(28, "No space")
    )


@pytest.mark.parametrize("is_disabled", [False, True], ids=["healthy", "failed"])
def test_a_stop_reports_appends_failures_and_the_final_compaction(
    tmp_path: Path, *, is_disabled: bool
) -> None:
    """Nothing the writer finished while stopping is left unreported."""
    writer = _writer(tmp_path / "cache-outcomes.jsonl")
    world = _world(tmp_path, writer)
    with mock.patch.object(
        outcome_store_state,
        "append_line",
        side_effect=[None, OSError(28, "No space")],
    ):
        writer.append(window_summary())
        writer.append(window_summary())
        if is_disabled:
            # The failed-service path asks the writer to stop without waiting.
            typ.cast("OutcomeShell", world.shell)._disable()
        world.shell.close()

    clean = sorted(
        (
            str(fields["store_operation"]),
            fields["store_events"],
            str(fields.get("record_shape")),
        )
        for fields in _stores(world, "none")
    )
    assert clean == [("append", 1, "2"), ("compact", 1, "2")], (
        "one summary for each operation, and no more"
    )
    (failed,) = _stores(world, "save_failed")
    assert failed["store_discarded"] == 1, "the failed append is counted"


def test_a_writer_that_does_not_stop_in_time_is_reported(
    stopping: tuple[StoreWriter, OutcomeWorld],
) -> None:
    """What a stuck writer holds cannot be counted, so say that it was left."""
    writer, world = stopping
    with stalled_append() as (entered, release):
        writer.append(window_summary())
        assert entered.wait(5.0), "the worker is inside the append"
        world.shell.close(0.05)
        release.set()
        close_writer(writer)

    (record,) = _stores(world, "stop_timeout")
    named = (record["store_operation"], record["store_discarded"])
    assert named == ("stop", 0), "one record names the gap"


def test_a_stop_given_no_timeout_waits_one_second(
    stopping: tuple[StoreWriter, OutcomeWorld], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default bound is what the worker's join is given."""
    writer, world = stopping
    # A still clock spends none of the bound before the join.
    shell = typ.cast("OutcomeShell", world.shell)
    resources = shell._resources  # pylint: disable=protected-access  # no public seam for the shutdown timer
    monkeypatch.setattr(resources, "_timer", Clock(now=lambda: 0.0))
    # The wait itself is the subject, and timing it would flake.
    worker = writer._thread  # pylint: disable=protected-access
    with stalled_append() as (entered, release):
        writer.append(window_summary())
        assert entered.wait(5.0), "the worker is inside the append"
        with mock.patch.object(worker, "join") as join:
            world.shell.close()
        release.set()
        close_writer(writer)

    assert pytest.approx(1.0) == OUTCOME_CLOSE_SECONDS, "the bound is one second"
    join.assert_called_once_with(OUTCOME_CLOSE_SECONDS)
    assert len(_stores(world, "stop_timeout")) == 1, "the stall is reported once"


@pytest.mark.parametrize(
    ("loading", "slow"),
    [(SLOW_SECONDS * 0.2, []), (SLOW_SECONDS, ["load"])],
    ids=["quick", "slow-load"],
)
def test_startup_operations_are_timed_apart(
    tmp_path: Path, *, loading: float, slow: list[str]
) -> None:
    """Salt creation and loading together do not make either one slow."""
    now = [100.0]
    real_salt = outcome_store.file_salt
    real_observe = outcome_store_state.StoreFiles.record_clock_observation
    loads = [loading]  # Only the startup observation is slow.

    def salt(path: Path) -> object:
        """Take most of the limit."""
        now[0] += SLOW_SECONDS * 0.9
        return real_salt(path)

    def observe(files: outcome_store_state.StoreFiles) -> object:
        """Take a little more of it while loading."""
        now[0] += loads.pop() if loads else 0.0
        return real_observe(files)

    with (
        mock.patch.object(outcome_store, "file_salt", salt),
        mock.patch.object(
            outcome_store_state.StoreFiles, "record_clock_observation", observe
        ),
    ):
        writer = StoreWriter(
            tmp_path / "cache-outcomes.jsonl",
            wall_clock=lambda: FIXED_NOW,
            monotonic_clock=lambda: now[0],
            keep_apart=JournalPolicy.keeps_apart,
        )
        close_writer(writer)

    timed = [result.operation for result in writer.take_results() if result.seconds]
    assert timed == slow, "only a step that reached the limit is timed apart"


def test_two_failed_appends_before_a_drain_give_one_record(
    stopping: tuple[StoreWriter, OutcomeWorld],
) -> None:
    """The writer coalesces failures; the discard count keeps every one."""
    writer, world = stopping
    with _refuse_appends():
        writer.append(window_summary())
        writer.append(window_summary())
        world.shell.close()

    failed = [
        fields
        for fields in _stores(world, "save_failed")
        if fields["store_operation"] == "append"
    ]
    assert [fields["store_discarded"] for fields in failed] == [2], "both counted"
    assert failed[0]["store_events"] == 2, "and says how many operations it is"
    assert "record_shape" not in failed[0], "a failure is never a summary"


@pytest.mark.parametrize(
    ("seconds", "is_slow"), [(SLOW_SECONDS - 0.001, False), (SLOW_SECONDS, True)]
)
def test_a_slow_clean_append_keeps_its_own_result(
    tmp_path: Path, *, seconds: float, is_slow: bool
) -> None:
    """The writer times each operation and keeps the slow ones apart."""
    now = [100.0]
    writer = _writer(tmp_path / "cache-outcomes.jsonl", now)
    durations = iter([seconds, 0.0])

    def write(*_args: object) -> None:
        """Take the next operation's time."""
        now[0] += next(durations)

    results: list[StoreResult] = []
    with mock.patch.object(outcome_store_state, "append_line", side_effect=write):
        writer.append(window_summary())
        writer.append(window_summary())
        close_writer(writer)
        results.extend(writer.take_results())

    appends = sorted(
        (result.records, result.seconds)
        for result in results
        if result.operation == "append"
    )
    expected = [(1, 0.0), (1, seconds)] if is_slow else [(2, 0.0)]
    assert appends == pytest.approx(expected), "only a slow append stands alone"


@pytest.mark.parametrize("seconds", [0.0, SLOW_SECONDS])
def test_a_slow_store_operation_is_written_one_by_one(
    tmp_path: Path, *, seconds: float
) -> None:
    """In summary mode a slow clean result still has its own record."""
    now = [100.0]
    writer = _writer(tmp_path / "cache-outcomes.jsonl", now)
    world = _world(tmp_path, writer)

    def write(*_args: object) -> None:
        """Take the configured time."""
        now[0] += seconds

    with mock.patch.object(outcome_store_state, "append_line", side_effect=write):
        writer.append(window_summary())
        world.shell.close()

    (append,) = [
        fields
        for fields in _stores(world, "none")
        if fields["store_operation"] == "append"
    ]
    assert ("record_shape" in append) is (seconds < SLOW_SECONDS), "kept apart"
    assert append.get("store_seconds", 0.0) == pytest.approx(seconds), "timed"


def test_a_slow_duration_survives_the_journal_schema() -> None:
    """The field the report diagnoses with passes real schema validation."""
    sink = RecordingSink()
    telemetry = OutcomeTelemetry(
        Metrics(sink),
        typ.cast("JournalTracer", None),
        policy=JournalPolicy(summarizes=True),
    )

    telemetry.store_result(StoreResult("append", "none", 1, 0, SLOW_SECONDS))

    (record,) = sink.records
    written = float(record["BUILD_LIMITS_STORE_SECONDS"])
    assert written == pytest.approx(SLOW_SECONDS), "the duration reaches the journal"


def test_a_failed_drain_is_warned_to_the_sink_the_shell_was_given(
    tmp_path: Path,
) -> None:
    """The shutdown warning goes to the injected port, and only once."""
    warnings: list[str] = []
    writer = FakeWriter()
    world = make_outcome_world(
        tmp_path, OutcomeWorldOptions(writer=writer, warn=warnings.append)
    )

    unreadable = OSError("cannot read the results")
    with mock.patch.object(writer, "take_results", side_effect=unreadable):
        world.shell.close()

    assert warnings == [
        "cache outcomes: not every store result could be read at shutdown"
    ], "one warning on the injected sink"


class _HeldSummary(PeriodSummary):
    """Keep what was counted instead of writing it."""

    def flush(self, metrics: object, now: float, *, force: bool = False) -> None:
        """Leave the interval open."""


def test_a_shell_uses_the_policy_and_summary_it_is_given(tmp_path: Path) -> None:
    """The supervisor stand-in has no policy to read, only the ports."""
    supervisor = SimpleNamespace(
        settings=SupervisorConfig(socket_path=tmp_path / "supervisor.sock"),
        metrics=RecordingMetrics(),
        tracer=None,
        clock=lambda: 0.0,
    )
    writer = FakeWriter()
    summary = _HeldSummary()
    shell = OutcomeShell(
        typ.cast("Supervisor", supervisor),
        dependencies=OutcomeDependencies(
            environment={"HOME": str(tmp_path)},
            writer=writer,
            policy=JournalPolicy(summarizes=True),
            summary=summary,
        ),
    )
    clean = StoreResult("append", "none", records=1)

    with mock.patch.object(writer, "take_results", return_value=(clean,)):
        shell.close()

    assert summary.stores, "the injected summary holds the clean result"
    assert not [e for e, _ in supervisor.metrics.events if e == "outcome_store"], (
        "the injected policy summarized it, so nothing was written"
    )


def test_a_close_that_raises_is_not_reported_as_a_timeout(tmp_path: Path) -> None:
    """The two faults need different remedies, so they read differently."""
    warnings: list[str] = []
    writer = FakeWriter()
    world = make_outcome_world(
        tmp_path, OutcomeWorldOptions(writer=writer, warn=warnings.append)
    )

    with mock.patch.object(writer, "close", side_effect=OSError("queue broken")):
        world.shell.close()

    assert not _stores(world, "stop_timeout"), "no bound ran out"
    expected = (
        "cache outcomes: closing the store writer failed; "
        "what it still holds may not be reported"
    )
    assert warnings == [expected], "one warning says what happened"
