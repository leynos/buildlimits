"""Shared factories for outcome-store tests, with the result waits re-exported."""

import contextlib
import threading
import time
import typing as typ
from unittest import mock

import pytest
from outcome_result_waits import WRITER_WAIT_SECONDS as WRITER_WAIT_SECONDS
from outcome_result_waits import wait_for_records as wait_for_records
from outcome_result_waits import wait_for_results as wait_for_results
from outcome_result_waits import wait_for_snapshot as wait_for_snapshot
from outcome_result_waits import worker_state
from outcome_store_clock import FIXED_NOW as _NOW
from outcome_test_helpers import window_summary as window_summary

from buildlimits import outcome_records, outcome_store_state
from buildlimits.outcome_ports import StoreResult
from buildlimits.outcome_store import StoreWriter

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt
    from pathlib import Path

    from buildlimits.outcome_key import Salt
    from buildlimits.outcome_ports import StoreFailure
    from buildlimits.outcome_record_format import StoreRecord
    from buildlimits.outcome_retention import RetentionPolicy
    from buildlimits.outcome_vocabulary import StoreReason

_SALT_NAME = "cache-outcomes.salt"


def wait_for_salt(
    writer: StoreWriter, timeout: float = WRITER_WAIT_SECONDS
) -> Salt | StoreFailure:
    """Wait for the writer's startup salt handoff during a test.

    Parameters
    ----------
    writer : StoreWriter
        The writer whose startup result is awaited.
    timeout : float
        Seconds to allow the worker to publish its salt.

    Returns
    -------
    Salt or StoreFailure
        The writer's startup result.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = writer.salt_result()
        if result is not None:
            return result
        threading.Event().wait(0.01)
    return pytest.fail(
        f"writer did not publish its salt result; {worker_state(writer)}"
    )


def close_writer(writer: StoreWriter, timeout: float = 2.0) -> None:
    """Close one test writer and require its worker to stop.

    A close that only expires its caller's bound can leave a write running
    after the test ends, where it is charged to an unrelated test. Requiring
    the worker to exit makes that fault visible in the test that caused it.

    Parameters
    ----------
    writer : StoreWriter
        The writer to close.
    timeout : float
        Seconds the writer's own ``close`` may wait; it caps this at one second.
        The worker is then given ``WRITER_WAIT_SECONDS`` to stop, because the
        final flush ends in ``fsync`` calls that a busy host can delay.

    Examples
    --------
    ``close_writer(writer)`` fails the current test if the worker is still
    running afterwards.
    """
    writer.close(timeout)
    if not worker_exited(writer, WRITER_WAIT_SECONDS):
        pytest.fail(
            f"the writer worker did not stop within its bound; {worker_state(writer)}"
        )


def worker_exited(writer: StoreWriter, timeout: float) -> bool:
    """Wait until the writer's worker has stopped, bounded by ``timeout``.

    ``close`` returns at its caller's bound whether or not the worker finished,
    so a test that deliberately lets that bound expire can still have a write
    running when it returns. Waiting here gives that write somewhere to finish:
    the descriptor guard samples the descriptor table as the test ends, and a
    write that resumes afterwards is charged to the test that caused it.

    This reads the worker through ``writer._thread``, the same narrow
    observation ``test_outcome_store_machine`` makes when it asserts that
    shutdown completed.

    Parameters
    ----------
    writer : StoreWriter
        The writer whose worker to wait for.
    timeout : float
        Seconds to wait before reporting that the worker is still running.

    Returns
    -------
    bool
        Whether the worker stopped within the bound.
    """
    # The join wakes the moment the worker exits, so the bound only matters to a
    # worker that never does.
    writer._thread.join(timeout)
    return not writer._thread.is_alive()


def salt_path(path: Path) -> Path:
    """Return the salt path beside one cache-outcome store.

    Returns
    -------
    Path
        The sibling salt path.
    """
    return path.with_name(_SALT_NAME)


def start_writer(
    path: Path,
    *,
    queue_capacity: int = 4096,
    wall_clock: cabc.Callable[[], dt.datetime] | None = None,
) -> StoreWriter:
    """Start a writer for one isolated temporary store.

    Returns
    -------
    StoreWriter
        The new asynchronous writer.
    """
    return StoreWriter(
        path,
        queue_capacity=queue_capacity,
        wall_clock=(lambda: _NOW) if wall_clock is None else wall_clock,
    )


def ready_writer(
    path: Path,
    *,
    queue_capacity: int = 4096,
    wall_clock: cabc.Callable[[], dt.datetime] | None = None,
) -> StoreWriter:
    """Start a writer after its startup salt and compaction have completed.

    Returns
    -------
    StoreWriter
        The initialized writer, ready to accept records.

    Examples
    --------
    ``ready_writer(path)`` returns only after startup compaction completes.
    """
    writer = start_writer(path, queue_capacity=queue_capacity, wall_clock=wall_clock)
    try:
        wait_for_salt(writer)
        wait_for_results(writer, operation="compact", reason="none")
    except BaseException:
        close_writer(writer, 1.0)
        raise
    return writer


def segment_writer(
    path: Path, policy: RetentionPolicy, now: dt.datetime
) -> StoreWriter:
    """Start a segmented writer and wait until it accepts appends.

    A segmented writer publishes its startup salt and reads its retained state
    before its first append is accepted, so the wait is on ``load`` rather than
    on the legacy compaction result.

    Returns
    -------
    StoreWriter
        The initialized writer, ready to accept records.
    """
    writer = StoreWriter(path, policy=policy, wall_clock=lambda: now)
    try:
        wait_for_salt(writer)
        wait_for_results(writer, operation="load")
    except BaseException:
        close_writer(writer, 1.0)
        raise
    return writer


@contextlib.contextmanager
def append_completion_barrier(finished: threading.Event) -> cabc.Generator[None]:
    """Mark an event once a writer append, post-append ageing included, returns.

    ``StoreFiles.append`` publishes its success result before it reads the
    clock to decide whether the oldest row has aged. A test that advanced the
    clock on the result could move it before that read, so the worker would
    observe a different skew or cutoff. The event is set after the append.

    Parameters
    ----------
    finished : threading.Event
        The event the test clears before each append and waits on afterwards.

    Yields
    ------
    None
        While the writer's append publishes ``finished`` when it returns.
    """
    append = outcome_store_state.StoreFiles.append

    def append_and_signal(
        files: outcome_store_state.StoreFiles,
        line: bytes,
        record: StoreRecord,
    ) -> None:
        """Run the writer's append, then mark its post-append ageing done."""
        try:
            append(files, line, record)
        finally:
            finished.set()

    with mock.patch.object(outcome_store_state.StoreFiles, "append", append_and_signal):
        yield


@contextlib.contextmanager
def running_writer(
    path: Path,
    *,
    queue_capacity: int = 4096,
    wall_clock: cabc.Callable[[], dt.datetime] | None = None,
) -> cabc.Generator[StoreWriter]:
    """Yield an initialized writer and always close its worker afterwards.

    A test that asserts against a fixed instant passes ``wall_clock`` so the
    writer's retention decisions do not depend on when the test runs.

    Yields
    ------
    StoreWriter
        The initialized writer, ready to accept records.

    Examples
    --------
    ``with running_writer(path) as writer`` closes the worker on exit.
    """
    writer = ready_writer(path, queue_capacity=queue_capacity, wall_clock=wall_clock)
    try:
        yield writer
    except BaseException:
        # Never mask the test's own failure with a shutdown assertion, but
        # still wait for the worker so a write cannot outlive the test.
        writer.close(1.0)
        worker_exited(writer, 1.0)
        raise
    close_writer(writer, 1.0)


def load_and_close(
    path: Path, *, reason: str, compact: bool = False
) -> tuple[Salt | StoreFailure, tuple[StoreResult, ...]]:
    """Load one prepared store and return its startup result before closing.

    Parameters
    ----------
    path : Path
        The store whose pre-existing contents should be loaded.
    reason : str
        Closed load reason expected from the store contents.
    compact : bool
        Whether the test expects startup compaction after loading.

    Returns
    -------
    tuple[Salt or StoreFailure, tuple[StoreResult, ...]]
        The active salt result and all startup outcomes observed.
    """
    writer = start_writer(path)
    try:
        salt = wait_for_salt(writer)
        observed = list(wait_for_results(writer, operation="load", reason=reason))
        if compact and not any(result.operation == "compact" for result in observed):
            observed.extend(
                wait_for_results(writer, operation="compact", reason="none")
            )
        return salt, tuple(observed)
    finally:
        writer.close(1.0)


def append_and_wait(
    writer: StoreWriter, record: StoreRecord
) -> tuple[StoreResult, ...]:
    """Append one typed row and wait for the writer's success result.

    Returns
    -------
    tuple[StoreResult, ...]
        The append result and any concurrently drained operations.
    """
    writer.append(record)
    return wait_for_results(writer, operation="append", reason="none")


def stored_records(path: Path) -> tuple[StoreRecord, ...]:
    """Decode and return the rows currently written to one store.

    Returns
    -------
    tuple[StoreRecord, ...]
        The validated records in file order.
    """
    return decoded_store(path).records


def decoded_store(path: Path) -> outcome_records.DecodedStore:
    """Read a valid store fixture or fail the current test clearly.

    Returns
    -------
    DecodedStore
        The validated header and records.
    """
    decoded = outcome_records.decode_lines(path.read_text(encoding="utf-8"))
    match decoded:
        case outcome_records.RecordFailure() as failure:
            pytest.fail(f"store fixture did not decode: {failure.reason}")
        case outcome_records.DecodedStore() as valid_store:
            return valid_store


def assert_failed_append(
    path: Path,
    results: tuple[StoreResult, ...],
    expected_records: tuple[StoreRecord, ...],
) -> None:
    """Check one rejected append and the rows that must remain on disk.

    Parameters
    ----------
    path : Path
        The store whose contents must remain stable after rejection.
    results : tuple[StoreResult, ...]
        Outcomes drained from the writer.
    expected_records : tuple[StoreRecord, ...]
        Complete rows that should remain after the failed append.
    """
    if StoreResult("append", "save_failed", 0, 1) not in results:
        pytest.fail("a rejected append is reported as one discarded row")
    if stored_records(path) != expected_records:
        pytest.fail("a rejected append preserves the complete rows")


def assert_load_result(
    results: tuple[StoreResult, ...], reason: StoreReason, discarded: int = 0
) -> None:
    """Check one closed load outcome and its discarded-row count.

    Parameters
    ----------
    results : tuple[StoreResult, ...]
        Outcomes drained from the writer.
    reason : str
        The closed load reason expected from the startup contents.
    discarded : int
        Number of old records excluded from the active store.
    """
    if StoreResult("load", reason, 0, discarded) not in results:
        pytest.fail(f"load reason {reason!r} reports {discarded} discarded rows")
