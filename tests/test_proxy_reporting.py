"""Follow real proxy queries through the wire to a direct supervisor."""

import collections.abc as cabc
import contextlib
import functools
import json
import socket
import threading
import types
import typing as typ
from pathlib import Path

import pytest
from groups_helpers import FakeGroups
from request_helpers import compile_request
from supervisor_helpers import one_slot_supervisor

from buildlimits import adapter_proxy, frame_payload, journal, proxy_observation
from buildlimits.adapter_invocation import encode_compile_request
from buildlimits.effect_dispatch import record_admitted
from buildlimits.journal_policy import RoutineLines, RoutineLineWriter
from buildlimits.metrics import Metrics
from buildlimits.metrics_schema import MAX_COUNTER
from buildlimits.pool import Token
from buildlimits.protocol import decode_request, encode_request
from buildlimits.proxy_notes import PROXY_ID_VARIABLE, PROXY_MS_VARIABLE, proxy_fields

if typ.TYPE_CHECKING:
    from buildlimits.groups import Groups


class ProxyUndeliveredSink:
    """Refuse proxy lookup metrics and accept unrelated metric records."""

    @staticmethod
    def emit(record: cabc.Mapping[str, str], **_options: object) -> bool:
        """Refuse only proxy observations without raising."""
        return record.get("BUILD_LIMITS_EVENT") != "proxy_lookup"


class BlockingDiagnosticStream:
    """Share a write lock between the metric warning and supervisor lines."""

    def __init__(self) -> None:
        """Create the lock and release signal used by the blocked warning."""
        self.lock = threading.Lock()
        self.warning_started = threading.Event()
        self.release_warning = threading.Event()
        self.lines: list[str] = []

    def write(self, text: str) -> int:
        """Block diagnostic output and record ordinary placement lines."""
        with self.lock:
            if "dropping compile-admission metrics" in text:
                self.warning_started.set()
                self.release_warning.wait()
            else:
                self.lines.append(text)
        return len(text)

    @staticmethod
    def flush() -> None:
        """Match the text stream interface used by ``print``."""


@pytest.mark.parametrize(
    ("answer", "failure"),
    [
        ("sleep 0.05; echo /missing", "proxy_answer_unusable"),
        ("exit 1", "proxy_unanswered"),
        ('sleep 0.05; echo "$PWD"', None),
    ],
)
def test_received_proxy_observation(
    tmp_path: Path, answer: str, failure: str | None
) -> None:
    """A cancelled first transmission counts once even when sent again."""
    rustup = tmp_path / "rustup"
    rustup.write_text(f"#!/bin/sh\n{answer}\n", encoding="utf-8")
    rustup.chmod(0o755)
    proxy = tmp_path / "rustc"
    proxy.symlink_to(rustup)
    compiler = tmp_path / "bin" / "rustc"
    compiler.parent.mkdir()
    compiler.touch(mode=0o755)
    request = compile_request()
    request.env.update(
        adapter_proxy.prepare_compile_environment(
            (str(proxy),),
            {},
            str(tmp_path),
            settings=adapter_proxy.ProxyLookupSettings(
                proxy_identity_factory=lambda: "b" * 32
            ),
        )
    )
    frame = encode_compile_request(request)
    with (
        one_slot_supervisor() as host,
        socket.socket(socket.AF_UNIX) as listener,
    ):
        listener.bind("")
        listener.listen()
        supervisor = host.supervisor
        for cancelled in (True, False):
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(listener.getsockname())
                client.sendall(frame)
                entry = supervisor.requests.accept(listener, supervisor.status)
                assert entry is not None, "the supervisor accepted the frame"
                summary = json.loads(json.dumps(supervisor.status()))["proxy_lookup"]
                assert summary["count"] == 1, summary
                assert summary["failures"] == ({failure: 1} if failure else {}), summary
                if cancelled:
                    supervisor.requests.cancel_queued(entry.request_id)
                    [cancelled_lookup] = host.sink.of_event("proxy_lookup")
                    assert not host.sink.of_event("request_admitted"), (
                        "the lookup metric precedes any successful placement"
                    )
                else:
                    record_admitted(supervisor, entry, cached=False)
        [metric] = host.sink.of_event("proxy_lookup")
        assert metric == cancelled_lookup, "a retry preserves the original sample"
        assert metric.get("BUILD_LIMITS_RESOLUTION_FAILURE") == failure, metric
        elapsed = float(metric["BUILD_LIMITS_PROXY_SECONDS"])
        assert elapsed == summary["total_ms"] / 1000, metric
        [admitted] = host.sink.of_event("request_admitted")
        assert "BUILD_LIMITS_PROXY_SECONDS" not in admitted, admitted
        if failure is None:
            assert elapsed >= 0.05, "the real proxy delay reaches the journal"


def test_optional_timing_at_frame_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request fitting exactly without timing still round-trips."""
    request = compile_request()
    original = encode_request(request)
    monkeypatch.setattr(frame_payload, "MAX_FRAME_BYTES", len(original) - 4)
    request.env[PROXY_ID_VARIABLE] = "a" * 32
    request.env[PROXY_MS_VARIABLE] = "123"
    assert decode_request(encode_compile_request(request)[4:]) == compile_request(), (
        "optional telemetry must not break admission"
    )


def test_retry_window_refreshes_only_recent_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Activity keeps the first lookup resident while the second ages out."""
    monkeypatch.setattr(proxy_observation, "RETRY_WINDOW", 2)
    observations = proxy_observation.ProxyObservations(counter_ceiling=MAX_COUNTER)
    for identity in "abacb":
        proxy_fields(
            observations, {PROXY_ID_VARIABLE: identity * 32, PROXY_MS_VARIABLE: "1"}
        )
    assert observations.summary.count == 4, "b is counted again after eviction"


def _two_entry_window(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[
    proxy_observation.ProxyObservations,
    proxy_observation.RetryIdentity,
    proxy_observation.RetryIdentity,
    proxy_observation.RetryIdentity,
]:
    """Seed a two-entry retry window and return its three test identities.

    Returns
    -------
    tuple[ProxyObservations, str, str, str]
        The window and the first, second and third identities.
    """
    monkeypatch.setattr(proxy_observation, "RETRY_WINDOW", 2)
    observations = proxy_observation.ProxyObservations(counter_ceiling=MAX_COUNTER)
    first, second, third = (
        proxy_observation.RetryIdentity(letter * 32) for letter in "abc"
    )
    observations.remember(first)
    observations.remember(second)
    return observations, first, second, third


def test_repeat_queries_and_updates_have_distinct_recency_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A query is read-only, while the named update refreshes a repeated token."""
    observations, first, second, third = _two_entry_window(monkeypatch)

    assert observations.is_repeat(first), "the identifier is in the window"
    observations.remember(third)
    assert not observations.is_repeat(first), "the oldest identifier was evicted"
    assert observations.is_repeat(second), "the second identifier stayed recent"

    observations, first, second, third = _two_entry_window(monkeypatch)
    observations.remember(first)
    observations.remember(third)
    assert observations.is_repeat(first), "the refreshed identifier stays recent"
    assert not observations.is_repeat(second), "the unrefreshed identifier was evicted"


def test_non_hexadecimal_identity_is_never_deduplicated() -> None:
    """Malformed identifiers cannot make a later observation disappear."""
    observations = proxy_observation.ProxyObservations(counter_ceiling=MAX_COUNTER)
    env = {PROXY_ID_VARIABLE: "g" * 32, PROXY_MS_VARIABLE: "1"}

    proxy_fields(observations, env)
    proxy_fields(observations, env)

    assert observations.summary.count == 2, "both uncorrelated samples count"


def test_failed_proxy_metric_diagnostic_is_suppressed() -> None:
    """A proxy metric failure cannot start a potentially blocking warning."""
    warnings: list[str] = []
    emitter = Metrics(ProxyUndeliveredSink(), warn=warnings.append)

    assert not emitter.emit("proxy_lookup", warn_on_loss=False, proxy_seconds=0.042), (
        "send failed"
    )
    assert emitter.dropped_records == 1, "the lost metric remains counted"
    assert not warnings, "the event-loop diagnostic is suppressed"


def proxy_request_frame(identity: str, *, fd_targets: tuple[int, ...] = ()) -> bytes:
    """Encode a compile with one bounded proxy observation."""
    request = compile_request(fd_targets)
    request.env[PROXY_ID_VARIABLE] = identity * 32
    request.env[PROXY_MS_VARIABLE] = "42"
    return encode_request(request)


@contextlib.contextmanager
def send_proxy_frame(
    listener: socket.socket, frame: bytes
) -> cabc.Generator[socket.socket]:
    """Connect one requester and send its complete compile frame."""
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(listener.getsockname())
        client.sendall(frame)
        yield client


def test_failed_metric_diagnostic_cannot_block_a_later_build() -> None:
    """A blocked metric warning cannot hold later supervisor dispatches."""
    build_progressed = threading.Event()
    stream = BlockingDiagnosticStream()
    stream_writer = typ.cast("typ.TextIO", stream)
    metrics = Metrics(
        ProxyUndeliveredSink(),
        warn=functools.partial(journal.log, stream=stream_writer),
    )

    with (
        one_slot_supervisor() as host,
        socket.socket(socket.AF_UNIX) as listener,
        contextlib.ExitStack() as clients,
    ):
        listener.bind("")
        listener.listen()
        supervisor = host.supervisor
        supervisor.listener = listener
        supervisor.metrics = metrics
        supervisor.requests.metrics = metrics
        lines = RoutineLineWriter(RoutineLines(enabled=True), stream_writer)
        supervisor.routine_lines = lines
        supervisor.requests.lines = lines
        supervisor.groups = typ.cast(
            "Groups",
            FakeGroups(order=[], placed=types.SimpleNamespace(exec_error=None)),
        )

        # A mismatched descriptor declaration is refused after its proxy
        # observation has been emitted, so it starts the warning without
        # reaching placement or writing a routine admission line.
        clients.enter_context(
            send_proxy_frame(listener, proxy_request_frame("a", fd_targets=(999999,)))
        )
        initial_dispatched = threading.Event()

        def dispatch_initial_build() -> None:
            """Observe whether the first proxy loss returns without stream release."""
            supervisor._dispatch("listener")
            initial_dispatched.set()

        def dispatch_later_build() -> None:
            """Drive the real listener and token handlers for the later build."""
            supervisor._dispatch("listener")
            supervisor._dispatch("pool")
            build_progressed.set()

        initial_worker = threading.Thread(target=dispatch_initial_build)
        worker = threading.Thread(target=dispatch_later_build)
        initial_worker.start()
        try:
            assert initial_dispatched.wait(5.0), (
                "the proxy loss returns before any diagnostic stream release"
            )
            assert not stream.warning_started.is_set(), (
                "the proxy observation does not attempt a blocking diagnostic"
            )
            clients.enter_context(send_proxy_frame(listener, proxy_request_frame("b")))
            host.pool.scripted.append(Token(b"first"))
            worker.start()
            progressed_before_release = build_progressed.wait(5.0)
        finally:
            stream.release_warning.set()
            initial_worker.join(timeout=2)
            if worker.ident is not None:
                worker.join(timeout=2)

    assert not initial_worker.is_alive(), "the initial dispatch completed"
    assert not worker.is_alive(), "the event-loop dispatch completed"
    assert progressed_before_release, "the later build was admitted without the stream"
    assert any("admitted request" in line for line in stream.lines), stream.lines
