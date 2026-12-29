"""Retire an automatic transaction whose retained tokens came back by attribution.

A stale drain can open a transaction and then finish on its own before the stop
is issued. Attribution returns the token and clears the live-work fault whose
root count the stop would wait on; without an explicit retirement the
transaction would keep the barrier and compile every new group directly for
ever. The 300-second limit is a literal so a change to the constant is a
disagreement.
"""

import dataclasses as dc
import typing as typ
from pathlib import Path

import pytest
from cache_recovery_barrier_helpers import unremovable_barrier
from cache_recovery_helpers import gauges
from cache_recovery_machines import scripted_machine, tick_phase
from cache_recovery_scenarios import retained_counts
from priority_capture import capture_recovery, lines_at

from buildlimits import cache_recovery, recovery_command
from buildlimits import recovery_policy as policy_core
from buildlimits.metrics import Metrics

if typ.TYPE_CHECKING:
    from cache_recovery_machines import ScriptedCache
    from conftest import RecordingSink

STALE_SECONDS = 300.0
BUSY = retained_counts(cached_moving=3)
RETURNED = gauges(queued=1)


def _open_stale(cache: ScriptedCache) -> None:
    """Open the automatic transaction on the retained drain's age."""
    assert tick_phase(cache, 0.0) == "idle", "a fresh host has no transaction"
    assert tick_phase(cache, STALE_SECONDS) == "quiescing", "age opens it"


def _retire_scene(tmp_path: Path, *, barrier_written: bool) -> ScriptedCache:
    """Return a transaction that has lost its premise at the chosen phase."""
    cache = scripted_machine(tmp_path, [BUSY], roots=2)
    _open_stale(cache)
    now = STALE_SECONDS + 1.0
    if barrier_written:
        assert tick_phase(cache, now) == "stopping", "the barrier is written"
        assert cache.cache.marker.exists(), "the scene holds a live barrier"
        now += 1.0
    cache.snapshot[0] = RETURNED
    # Script a prior fault and a running age so the retirement must clear both.
    transaction = cache.machine.transaction
    cache.machine.transaction.commit(
        dc.replace(transaction.state, last_fault=policy_core.Fault.OPERATION)
    )
    cache.machine.drain_age.record(1, now=0.0)
    assert tick_phase(cache, now) == "idle", "returned work opens no stop"
    return cache


@pytest.mark.parametrize("barrier_written", [False, True], ids=["before", "after"])
def test_attribution_returning_the_last_token_retires_the_transaction(
    tmp_path: Path,
    barrier_written: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A token that returned itself needs neither a stop nor a barrier."""
    cache = _retire_scene(tmp_path, barrier_written=barrier_written)
    described = recovery_command.describe(cache.machine.view, STALE_SECONDS + 2.0)

    assert not cache.cache.marker.exists(), "no barrier outlives the transaction"
    assert cache.cache.verbs == ["start"], "the unit is asked to start once"
    assert cache.cache.marker_at_start is False, (
        "the barrier is gone before the start is requested"
    )
    assert cache.machine.drain_age.since is None, "the retained age is reset"
    assert cache.released == [True], "the recovery hold is released once"
    assert described["attempts"] == 0, "a retirement spends no retry"
    assert described["last_fault"] is None, "a retirement is not a fault"
    assert "attribution returned every retained token" in capsys.readouterr().err, (
        "the journal explains why the cache was not stopped"
    )


def _failure_records(sink: RecordingSink) -> list[dict[str, str]]:
    """Select the recovery-failure counter records."""
    return [
        record
        for record in sink.records
        if record.get("BUILD_LIMITS_EVENT") == "cache_recovery"
        and "BUILD_LIMITS_RECOVERY_FAILURES" in record
    ]


def _drive_to_idle(cache: ScriptedCache, now: float) -> float:
    """Retry the failed retirement until the give-up limit ends it."""
    for _ in range(cache_recovery.RECOVERY_FAILURE_LIMIT + 1):
        now += cache_recovery.RECOVERY_MAX_RETRY_SECONDS
        if tick_phase(cache, now) == "idle":
            return now
    return now


def _barrier_writes_fail(monkeypatch: pytest.MonkeyPatch, marker: Path) -> None:
    """Refuse every later write of the guarded barrier."""

    def refuse(self: Path, data: str, **kwargs: str | None) -> int:
        """Refuse the guarded barrier's write and act normally otherwise."""
        if self == marker:
            msg = "Read-only file system"
            raise OSError(msg)
        return Path.write_text(self, data, **kwargs)

    monkeypatch.setattr(Path, "write_text", refuse)


def _failure_scene(
    tmp_path: Path, metric_sink: RecordingSink
) -> tuple[ScriptedCache, float]:
    """Open a written-barrier transaction that is about to lose its token."""
    cache = scripted_machine(tmp_path, [BUSY], roots=2)
    cache.machine.metrics = Metrics(metric_sink)
    _open_stale(cache)
    assert tick_phase(cache, STALE_SECONDS + 1.0) == "stopping", (
        "the scene holds a written barrier"
    )
    cache.snapshot[0] = RETURNED
    return cache, STALE_SECONDS + 2.0


def _exhausted(cache: ScriptedCache, now: float, metric_sink: RecordingSink) -> float:
    """Drive the failed retirement to its give-up limit and check the report."""
    now = _drive_to_idle(cache, now)
    assert recovery_command.describe(cache.machine.view, now)["phase"] == "idle", (
        "the transaction gives up at the failure limit"
    )
    failures = _failure_records(metric_sink)
    assert len(failures) == 1, "the faulted ending counts one failure"
    assert failures[0]["BUILD_LIMITS_PHASE"] == "stopping", (
        "the failure is attributed to the phase that could not retire"
    )
    return now


def test_a_barrier_that_cannot_be_cleared_reports_and_stops_retrying(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    metric_sink: RecordingSink,
) -> None:
    """A retirement that cannot clear its barrier ends at the retry limit."""
    cache, now = _failure_scene(tmp_path, metric_sink)
    unremovable_barrier(monkeypatch, cache.cache.marker)

    assert tick_phase(cache, now) == "stopping", "a failed clear is retried"
    assert cache.cache.marker.exists(), "the unremovable barrier stays"
    assert "start" not in cache.cache.verbs, "no start follows a failed clear"
    held = len(cache.held)
    now = _exhausted(cache, now, metric_sink)

    assert len(cache.held) > held, "the retries renewed the cache hold"
    idle_holds = len(cache.held)
    assert tick_phase(cache, now + 1.0) == "idle", "a finished transaction stays idle"
    assert len(cache.held) == idle_holds, "an idle transaction renews no hold"


def test_a_refused_start_reports_and_stops_retrying(
    tmp_path: Path,
    metric_sink: RecordingSink,
) -> None:
    """A start the manager refuses ends the retirement at the retry limit."""
    cache, now = _failure_scene(tmp_path, metric_sink)
    cache.cache.refuse = "start"

    assert tick_phase(cache, now) == "stopping", "a refused start is retried"
    assert cache.cache.marker_at_start is False, (
        "the unit's own condition saw no barrier at the start"
    )
    assert cache.cache.marker.exists(), (
        "a failed retirement restores the barrier for a later stop"
    )
    now = _exhausted(cache, now, metric_sink)

    assert cache.cache.verbs.count("start") >= 1, "the start was requested"
    assert not cache.cache.marker.exists(), (
        "the final failed clear leaves no barrier behind"
    )


def test_describing_a_transaction_does_not_age_its_clock(tmp_path: Path) -> None:
    """The status query reads the age without recording a reading."""
    cache = scripted_machine(tmp_path, [BUSY], roots=2)
    cache.machine.drain_age.record(1, now=10.0)

    recovery_command.describe(cache.machine.view, 20.0)

    assert cache.machine.drain_age.since == pytest.approx(10.0), (
        "the query left the run alone"
    )


def test_describing_a_transaction_does_not_start_its_clock(tmp_path: Path) -> None:
    """A status query does not initialize an unstarted drain clock."""
    cache = scripted_machine(tmp_path, [BUSY], roots=2)

    recovery_command.describe(cache.machine.view, 20.0)

    assert cache.machine.drain_age.since is None, "the query did not start the run"


def test_a_failed_restore_cannot_stop_without_a_barrier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    metric_sink: RecordingSink,
) -> None:
    """A new drain after a failed restore cannot stop behind no barrier."""
    cache, now = _failure_scene(tmp_path, metric_sink)
    cache.cache.refuse = "start"
    assert tick_phase(cache, now) == "stopping", "the refused start is retried"

    _barrier_writes_fail(monkeypatch, cache.cache.marker)
    now += cache_recovery.RECOVERY_MAX_RETRY_SECONDS
    assert tick_phase(cache, now) == "stopping", "the failed restore is recorded"

    # A new drain with a zero-root proof would otherwise pass the stop guards.
    cache.snapshot[0] = gauges(queued=1, server_drain=1)
    cache.roots[0] = 0
    now += cache_recovery.RECOVERY_MAX_RETRY_SECONDS
    assert tick_phase(cache, now) == "stopping", (
        "a stop cannot run behind an absent barrier"
    )
    assert "stop" not in cache.cache.verbs, "no stop was requested"


def test_a_retained_token_keeps_the_transaction(
    tmp_path: Path,
) -> None:
    """The premise lapses only when the retained set is empty."""
    cache = scripted_machine(tmp_path, [BUSY], roots=2)
    _open_stale(cache)

    assert tick_phase(cache, STALE_SECONDS + 1.0) == "stopping", (
        "the barrier is written"
    )
    assert tick_phase(cache, STALE_SECONDS + 2.0) == "stopping", (
        "a retained token still holds the transaction"
    )
    assert cache.cache.marker.exists(), "its barrier stays"


def test_a_manual_transaction_still_stops_with_no_retained_token(
    tmp_path: Path,
) -> None:
    """The operator's explicit request keeps its meaning."""
    cache = scripted_machine(tmp_path, [gauges(queued=1)], roots=2)
    cache.machine.request("manual", 0.0)

    assert tick_phase(cache, 1.0) == "stopping", "the manual barrier is written"
    assert tick_phase(cache, 2.0) == "accounting", "the manual stop is issued"
    assert cache.cache.verbs == ["stop"], "only the stop was asked for"


def test_a_retirement_that_gives_up_still_ends_the_retained_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    metric_sink: RecordingSink,
) -> None:
    """A later drain must not inherit the age of the one attribution ended."""
    cache, now = _failure_scene(tmp_path, metric_sink)
    unremovable_barrier(monkeypatch, cache.cache.marker)
    cache.machine.drain_age.record(1, now=0.0)

    now = _exhausted(cache, now, metric_sink)
    cache.snapshot[0] = BUSY
    cache.machine.tick(now + 1.0)

    assert cache.machine.drain_age.elapsed(now + 1.0) < STALE_SECONDS, (
        "the new retention is timed from its own start"
    )


def test_running_out_of_attempts_writes_one_error_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metric_sink: RecordingSink
) -> None:
    """The failing machine itself asks for the operator, once, at error."""
    lines = capture_recovery(monkeypatch)
    cache, now = _failure_scene(tmp_path, metric_sink)
    unremovable_barrier(monkeypatch, cache.cache.marker)

    _exhausted(cache, now, metric_sink)

    errors = lines_at(lines, "ERR")
    assert len(errors) == 1, lines
    assert errors[0].startswith("cache recovery needs operator action"), errors
