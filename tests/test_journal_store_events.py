"""Every store record says how many writer operations it stands for."""

import tempfile
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from conftest import RecordingSink
from hypothesis import example, given, settings
from hypothesis import strategies as st
from outcome_result_waits import wait_for_results
from outcome_store_clock import FIXED_NOW
from outcome_store_helpers import close_writer, wait_for_salt
from outcome_test_helpers import window_summary

from buildlimits import outcome_store_state
from buildlimits.journal_success import SLOW_SECONDS, JournalPolicy
from buildlimits.metrics import Metrics
from buildlimits.outcome_ports import StoreResult
from buildlimits.outcome_store import StoreWriter
from buildlimits.outcome_telemetry import OutcomeTelemetry

if typ.TYPE_CHECKING:
    from buildlimits.outcome_vocabulary import StoreOperation, StoreReason
    from buildlimits.tracing import JournalTracer


def _writer(path: Path, now: list[float]) -> StoreWriter:
    """Start a writer on a hand-driven clock and drain its start-up results."""
    writer = StoreWriter(
        path,
        wall_clock=lambda: FIXED_NOW,
        monotonic_clock=lambda: now[0],
        keep_apart=JournalPolicy.keeps_apart,
    )
    wait_for_salt(writer)
    wait_for_results(writer, operation="compact", reason="none")
    writer.take_results()
    return writer


_OPERATION = st.tuples(
    st.sampled_from(["append", "compact", "seal", "load"]),
    st.sampled_from(["none", "save_failed"]),
    st.booleans(),  # A diagnostic about an operation already counted.
    st.booleans(),  # The operation takes long enough to be slow.
    st.booleans(),  # Drain after this operation.
)


@settings(max_examples=150, deadline=None)
@given(operations=st.lists(_OPERATION, max_size=12), summarize=st.booleans())
# Two of one kind share a record; a slow one is written on its own.
@example(operations=[("append", "none", False, False, False)] * 2, summarize=True)
@example(operations=[("seal", "none", False, True, False)] * 2, summarize=False)
def test_the_events_of_all_records_sum_to_the_operations(
    operations: list[tuple[str, str, bool, bool, bool]], *, summarize: bool
) -> None:
    """Coalescing and summarizing never hide how many operations ran."""
    sink = RecordingSink()
    telemetry = OutcomeTelemetry(
        Metrics(sink),
        typ.cast("JournalTracer", None),
        policy=JournalPolicy(summarizes=summarize),
    )
    with tempfile.TemporaryDirectory() as directory:
        now = [100.0]
        writer = _writer(Path(directory) / "cache-outcomes.jsonl", now)
        try:
            for operation, reason, diagnostic, slow, drain in operations:
                now[0] += SLOW_SECONDS if slow else 0.0
                # The worker's own path, so that slow results are timed.
                writer._publish_timed(
                    StoreResult(
                        typ.cast("StoreOperation", operation),
                        typ.cast("StoreReason", reason),
                        events=0 if diagnostic else 1,
                    )
                )
                if drain:
                    for result in writer.take_results():
                        telemetry.store_result(result)
            for result in writer.take_results():
                telemetry.store_result(result)
        finally:
            close_writer(writer)
    telemetry.flush(0.0, force=True)

    counted = sum(
        int(record["BUILD_LIMITS_STORE_EVENTS"])
        for record in sink.records
        if record["BUILD_LIMITS_EVENT"] == "outcome_store"
    )
    performed = sum(not diagnostic for _, _, diagnostic, _, _ in operations)
    assert counted == performed, "each operation is counted exactly once"


@pytest.mark.parametrize(
    ("compaction", "append", "slow"),
    [(SLOW_SECONDS, 0.0, []), (0.0, SLOW_SECONDS, ["append"])],
    ids=["slow-failure-then-quick-append", "quick-failure-then-slow-append"],
)
def test_a_failed_operation_ends_its_own_time(
    tmp_path: Path, *, compaction: float, append: float, slow: list[str]
) -> None:
    """One queued item's failure does not lend its time to the next result."""
    now = [100.0]
    writer = _writer(tmp_path / "cache-outcomes.jsonl", now)

    def settle_then_append(
        files: outcome_store_state.StoreFiles, *_row: object
    ) -> None:
        """Publish a failed compaction, then a clean append, from the worker."""
        now[0] += compaction
        files.publish(StoreResult("compact", "save_failed"))
        now[0] += append
        files.publish(StoreResult("append", "none", records=1))

    with mock.patch.object(
        outcome_store_state.StoreFiles, "append", settle_then_append
    ):
        writer.append(window_summary())
        close_writer(writer)

    timed = [result.operation for result in writer.take_results() if result.seconds]
    assert timed == slow, "only the operation that was slow is timed"
