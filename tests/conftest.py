"""Shared fixtures and collection policy.

The recording fixtures (``metric_sink``, ``metrics``, ``telemetry``) give
compile-admission metric tests a transport that keeps bounded native records.
``socket_pair`` yields a connected stream pair, and ``selector`` yields a
selector closed before its descriptors can be recycled. The teardown fixtures
keep a test from leaving descriptors to the garbage collector:
``recovery_harnesses`` builds recovery supervisors and closes each one's
resources, and ``owned`` unwinds whatever a test enters into it, such as
sockets, pools and ``contextlib.closing`` supervisors, in reverse order after
the test.

``unflushed_disk`` makes ``os.fsync`` return at once for the whole test
process, so no test waits on the host's disk.

The module also carries the collection hook that skips tests marked
``fizzbee`` unless ``BUILD_LIMITS_MODEL_CHECK=1``; the reason is written once
there rather than in every module that runs the checker.
"""

import collections
import contextlib
import os
import selectors
import socket
import typing as typ

import pytest
from cache_recovery_harness import HarnessFactory
from fizzbee_spike import missing_opt_in_reason
from restart_world import RestartWorld

from buildlimits.adapter_progress import ProgressEvent, render
from buildlimits.config import SupervisorConfig
from buildlimits.heartbeat_writer import ProgressWriter
from buildlimits.journal_priority import Priority
from buildlimits.metrics import Metrics
from buildlimits.supervisor import Supervisor, SupervisorTelemetry

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Skip every ``fizzbee`` test unless the checker run is opted into.

    Running the pinned binary is opt-in, following ``BUILD_LIMITS_HOST_ACCEPTANCE``.
    Applying the skip here, rather than in each module, keeps the reason in one
    place, so a new model test cannot forget it and quietly run a checker on a
    machine that has not installed one.

    Parameters
    ----------
    config : pytest.Config
        Unused; present for the hook's signature.
    items : list[pytest.Item]
        The collected tests, edited in place.
    """
    del config
    reason = missing_opt_in_reason()
    if reason is None:
        return
    skip = pytest.mark.skip(reason=reason)
    for item in items:
        if item.get_closest_marker("fizzbee") is not None:
            item.add_marker(skip)


@pytest.fixture
def world() -> cabc.Iterator[RestartWorld]:
    """Provide a real-systemd restart scenario's world; release all it owned.

    Yields
    ------
    RestartWorld
        The world, whose supervisors, builds and restarts close at teardown.
    """
    state = RestartWorld()
    try:
        yield state
    finally:
        state.close()


class RecordingSink:
    """Keep bounded native records for behavioural assertions.

    Attributes
    ----------
    records : list[dict[str, str]]
        Copies of all received records.
    """

    def __init__(self) -> None:
        """Start without records."""
        self.records: list[dict[str, str]] = []
        self.priorities: list[Priority] = []

    def emit(
        self, record: cabc.Mapping[str, str], *, priority: Priority = Priority.INFO
    ) -> bool:
        """Keep an independent copy of one record and the priority it came with.

        Parameters
        ----------
        record : Mapping[str, str]
            Validated journal fields.
        priority : Priority
            The priority the emitter decided.

        Returns
        -------
        bool
            ``True``: the record was kept, so nothing was lost.
        """
        self.records.append(dict(record))
        self.priorities.append(priority)
        return True

    def of_event(self, event: str) -> list[dict[str, str]]:
        """Select the records of one metric event, in emission order.

        Parameters
        ----------
        event : str
            The ``BUILD_LIMITS_EVENT`` value to keep.

        Returns
        -------
        list[dict[str, str]]
            The matching records.
        """
        return [
            record
            for record in self.records
            if record.get("BUILD_LIMITS_EVENT") == event
        ]


@pytest.fixture
def metric_sink() -> RecordingSink:
    """Provide a fresh record sink.

    Returns
    -------
    RecordingSink
        A transport owned by one test.
    """
    return RecordingSink()


@pytest.fixture
def metrics(metric_sink: RecordingSink) -> Metrics:
    """Provide the supervisor emitter over the recording sink.

    Parameters
    ----------
    metric_sink : RecordingSink
        Destination for emitted records.

    Returns
    -------
    Metrics
        A validating emitter with no diagnostic output.
    """
    return Metrics(metric_sink)


@pytest.fixture
def telemetry(metric_sink: RecordingSink) -> tuple[Metrics, RecordingSink]:
    """Provide one emitter and its recording transport.

    Parameters
    ----------
    metric_sink : RecordingSink
        The test's transport.

    Returns
    -------
    tuple[Metrics, RecordingSink]
        The emitter and sink for one lifecycle test.
    """
    return Metrics(metric_sink), metric_sink


@pytest.fixture
def observed_supervisor(metrics: Metrics) -> cabc.Iterator[Supervisor]:
    """Provide one metrics-enabled supervisor at a fixed monotonic time.

    Yields
    ------
    Supervisor
        A supervisor that owns the test's metrics emitter and selector.
    """
    instance = Supervisor(
        SupervisorConfig(),
        clock=lambda: 3.0,
        telemetry=SupervisorTelemetry(metrics=metrics),
    )
    yield instance
    instance.selector.close()


@pytest.fixture
def selector() -> cabc.Iterator[selectors.BaseSelector]:
    """Close each test selector deterministically before its descriptors recycle.

    Yields
    ------
    selectors.BaseSelector
        A selector owned by one test, closed at teardown.
    """
    with selectors.DefaultSelector() as owned:
        yield owned


@pytest.fixture
def socket_pair() -> cabc.Iterator[tuple[socket.socket, socket.socket]]:
    """Provide a connected stream pair, closed after the test.

    Yields
    ------
    tuple[socket.socket, socket.socket]
        The requester's end and the supervisor's end of one connection.
    """
    client, server = socket.socketpair()
    yield client, server
    client.close()
    server.close()


@pytest.fixture
def recovery_harnesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> cabc.Iterator[HarnessFactory]:
    """Provide a factory whose supervisors are closed after the test.

    Yields
    ------
    HarnessFactory
        Builds recovery harnesses; the fixture closes every one at teardown,
        so no supervisor leaves its selector's descriptor to the collector.
    """
    with contextlib.ExitStack() as owned:
        yield HarnessFactory(tmp_path, monkeypatch, owned)


@pytest.fixture
def owned() -> cabc.Iterator[contextlib.ExitStack]:
    """Provide a stack that closes whatever a test enters into it.

    Enter a ``contextlib.closing`` supervisor, a socket or any other
    descriptor owner here rather than leaving it to the garbage collector,
    whose timing decides which later test sees the descriptor.

    Yields
    ------
    contextlib.ExitStack
        Unwound in reverse order at teardown, even after a failed test.
    """
    with contextlib.ExitStack() as stack:
        yield stack


@pytest.fixture(scope="session", autouse=True)
def unflushed_disk() -> cabc.Iterator[None]:
    """Make ``os.fsync`` return at once for every test in this process.

    The writer and archiver end each store step in an ``fsync``. A test cannot
    observe durability, only the order and failure of the calls, and the tests
    that assert those spy on or replace ``os.fsync`` themselves, so none of them
    needs the flush to reach the disk. On a shared host a real flush can wait
    tens of seconds behind other builds' writes, which failed tests for the
    disk's latency and not for anything they check. The fixture is session
    scoped, so it adds no function-scoped fixture to a Hypothesis test, and each
    xdist worker patches its own process.

    Yields
    ------
    None
        Control while ``os.fsync`` is the no-op.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "fsync", lambda _descriptor: None)
        yield


class RecordedProgress(collections.UserList[ProgressEvent]):
    """Capture rendered observations before notice suppression."""

    def render(self, event: ProgressEvent) -> str | None:
        """Record one observation and return its ordinary diagnostic line.

        Returns
        -------
        str | None
            The rendered line, or None for a silent stage.
        """
        line = render(event)
        self.append(event)
        return line


@pytest.fixture
def progress_events() -> RecordedProgress:
    """Supply a per-invocation renderer with an ordered event history.

    Returns
    -------
    RecordedProgress
        A fresh observation log for this test.
    """
    return RecordedProgress()


@pytest.fixture
def progress_writer() -> cabc.Iterator[ProgressWriter]:
    """Capture asynchronous notices through the same file descriptor as the CLI.

    Yields
    ------
    ProgressWriter
        A writer borrowing the captured stderr descriptor.
    """
    # Pytest changes sys.stderr between fixture setup and test execution.
    with os.fdopen(2, "w", closefd=False) as stream:
        yield ProgressWriter(stream)


@pytest.fixture
def progress_capture(
    progress_events: RecordedProgress, progress_writer: ProgressWriter
) -> tuple[RecordedProgress, ProgressWriter]:
    """Pair a renderer history with the worker that must drain before assertions.

    Returns
    -------
    tuple[RecordedProgress, ProgressWriter]
        The event log and writer for one invocation.
    """
    return progress_events, progress_writer
