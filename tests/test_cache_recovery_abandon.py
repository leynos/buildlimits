"""Retire an automatic transaction whose retained tokens came back by attribution.

A stale drain can open a transaction and then finish on its own before the stop
is issued. Attribution returns the token and clears the live-work fault whose
root count the stop would wait on; without an explicit retirement the
transaction would keep the barrier and compile every new group directly for
ever. The 300-second limit is a literal so a change to the constant is a
disagreement.
"""

import typing as typ

import pytest
from cache_recovery_helpers import gauges
from cache_recovery_machines import scripted_machine, tick_phase
from cache_recovery_scenarios import retained_counts

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cache_recovery_machines import ScriptedCache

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
    cache.machine.record_fault("an earlier stop fault")
    cache.machine.drain_age.observe(1, now=0.0)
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
    described = cache.machine.describe(STALE_SECONDS + 2.0)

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
