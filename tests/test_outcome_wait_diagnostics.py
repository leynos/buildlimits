"""A writer wait that expires names what the worker was doing."""

from pathlib import Path

from outcome_store_fault_helpers import stalled_append
from outcome_store_helpers import (
    WRITER_WAIT_SECONDS,
    close_writer,
    running_writer,
    window_summary,
    worker_state,
)
from outcome_test_helpers import STORE_EPOCH as NOW


def test_a_stalled_worker_is_named_by_the_call_it_is_parked_in(
    tmp_path: Path,
) -> None:
    """The state shows the stack, so a stalled file call is told from a dead worker."""
    path = tmp_path / "cache-outcomes.jsonl"
    with running_writer(path, wall_clock=lambda: NOW) as writer:
        with stalled_append() as (entered, release):
            writer.append(window_summary())
            assert entered.wait(WRITER_WAIT_SECONDS), "the worker entered the stall"
            state = worker_state(writer)
            release.set()

    assert "the worker is running" in state, "a live worker is described"
    assert "in stall" in state, "the stack names the call that holds it"


def test_a_stopped_worker_is_reported_as_exited(tmp_path: Path) -> None:
    """A worker that has gone cannot answer, and the state says so."""
    path = tmp_path / "cache-outcomes.jsonl"
    with running_writer(path, wall_clock=lambda: NOW) as writer:
        close_writer(writer)
        state = worker_state(writer)

    assert state == "the worker has exited", "no stack is invented for a dead worker"
