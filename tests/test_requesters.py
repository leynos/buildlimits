"""Tests for how the supervisor accepts requests and their descriptors."""

import os
import selectors
import socket
import typing as typ
from pathlib import Path

import pytest

from buildlimits.attributes import AttributePlan, ProcessAttributes
from buildlimits.journal_priority import Priority
from buildlimits.protocol import (
    CompileRequest,
    Exit,
    StatusReport,
    StatusRequest,
    decode_reply,
    encode_frame,
    encode_request,
    recv_frame,
    send_frame,
)
from buildlimits.request_observation import RequestObservation
from buildlimits.requesters import Pending, Requests, listen

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _open_descriptors() -> set[int]:
    """List the descriptors this process has open."""
    return {int(entry.name) for entry in Path("/proc/self/fd").iterdir()}


@pytest.fixture
def listener(tmp_path: Path) -> cabc.Iterator[socket.socket]:
    """Provide the supervisor's listening socket in a private directory."""
    sock = listen(tmp_path / "run" / "supervisor.sock")
    yield sock
    sock.close()


def _send(listener: socket.socket, frame: bytes) -> socket.socket:
    """Connect as a client and send one frame carrying a descriptor."""
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(listener.getsockname())
    read_end, write_end = os.pipe()
    send_frame(client, frame, [read_end])
    os.close(read_end)
    os.close(write_end)
    return client


def _accept(listener: socket.socket) -> set[int]:
    """Accept one request and report the descriptors it left open."""
    with selectors.DefaultSelector() as selector:
        requests = Requests(selector, clock=lambda: 0.0)
        before = _open_descriptors()
        entry = requests.accept(listener, status=lambda: {"healthy": True})
        assert entry is None, "the request is not recorded"
        return _open_descriptors() - before


def test_a_rejected_request_closes_its_descriptors(listener: socket.socket) -> None:
    """A frame that does not decode leaves none of its descriptors behind."""
    client = _send(listener, encode_frame({"type": "unknown"}))
    try:
        assert _accept(listener) == set(), "a rejected request leaks no descriptor"
        assert client.recv(1) == b"", "the rejected connection is closed"
    finally:
        client.close()


def test_a_status_request_closes_its_descriptors(listener: socket.socket) -> None:
    """A status request is answered and any descriptors it carried are closed."""
    client = _send(listener, encode_request(StatusRequest()))
    try:
        assert _accept(listener) == set(), "a status request leaks no descriptor"
        frame = recv_frame(client)
        assert frame is not None, "the status request is answered"
        body, _fds = frame
        assert decode_reply(body) == StatusReport({"healthy": True}), (
            "the answer is the status report"
        )
    finally:
        client.close()


def _secret_pending(
    request_id: int,
    conn: socket.socket | None,
    *,
    arrived: float,
    admitted: float | None = None,
) -> Pending:
    """Record a request whose identifying fields must never reach a metric.

    Returns
    -------
    Pending
        A request carrying a secret label, directory and environment value.
    """
    request = CompileRequest(
        ("rustc",),
        "/secret/crate",
        {"TOKEN": "private"},
        ProcessAttributes(0o22, 0, {}),
        (),
        "secret",
    )
    return Pending(
        request_id,
        conn,
        request,
        [],
        AttributePlan(0o22, 0, {}),
        arrived=arrived,
        admitted=admitted,
    )


@pytest.mark.parametrize("ending", ["finish", "refuse"])
def test_terminal_metrics_measure_zero_admission_time(
    metrics, metric_sink, ending
) -> None:
    """An admitted timestamp of zero is present and is not an arrival fallback."""
    with selectors.DefaultSelector() as selector:
        requests = Requests(
            selector, clock=lambda: 5.0, observation=RequestObservation(metrics=metrics)
        )
        requests.pending[1] = _secret_pending(1, None, arrived=-2.0, admitted=0.0)
        if ending == "refuse":
            requests.refuse(1, "launch-failed")
            requests.refuse(1, "launch-failed")
        else:
            requests.finish(1, Exit(code=0))
            requests.finish(1, Exit(code=0))
    assert len(metric_sink.records) == 1, "forgotten requests emit nothing"
    record = metric_sink.records[0]
    assert record["BUILD_LIMITS_WAIT_SECONDS"] == "2.000", (
        "zero is a valid admission time"
    )
    assert record["BUILD_LIMITS_RUNTIME_SECONDS"] == "5.000", (
        "runtime starts at admission"
    )
    assert "secret" not in str(record) and "private" not in str(record), (
        "identity-free metrics"
    )


def test_disconnect_emits_one_terminal_record(metrics, metric_sink) -> None:
    """Queued cancellations finish now; admitted cancellations finish after drain."""
    with selectors.DefaultSelector() as selector:
        requests = Requests(
            selector, clock=lambda: 4.0, observation=RequestObservation(metrics=metrics)
        )
        for number in (1, 2):
            client, server = socket.socketpair()
            requests.pending[number] = _secret_pending(number, server, arrived=0.0)
            selector.register(server, selectors.EVENT_READ)
            client.close()
            assert requests.disconnected(number) is not None, "disconnect noticed"
        requests.pending[2].admitted = 0.0
        requests.cancel_queued(1)
        requests.finish(2, Exit(signal=15))
        requests.cancel_queued(1)
    assert len(metric_sink.records) == 2, "each request finishes once"
    assert all(
        r["BUILD_LIMITS_CANCELLATION"] == "disconnect" for r in metric_sink.records
    ), "cause kept"
    assert all(r["BUILD_LIMITS_OUTCOME"] == "cancelled" for r in metric_sink.records), (
        "cancellations classified"
    )


@pytest.mark.parametrize(
    ("exit_", "is_written"),
    [(Exit(code=0), False), (Exit(code=1), True)],
    ids=["clean-finish", "failed-finish"],
)
def test_finish_routes_the_line_through_the_routine_setting(
    capsys: pytest.CaptureFixture[str], exit_: Exit, *, is_written: bool
) -> None:
    """A clean finish is suppressed by default; a failure is always written."""
    with selectors.DefaultSelector() as selector:
        requests = Requests(selector, clock=lambda: 1.0)
        requests.pending[1] = _secret_pending(1, None, arrived=0.0)
        requests.finish(1, exit_)
    written = capsys.readouterr().err
    assert bool(written) is is_written, (
        "the request table routes the line through the routine setting"
    )
    if is_written:
        assert "finished request 1" in written, "the failure's line reaches stderr"
        assert "code=1" in written, "the line reports the failing exit status"


@pytest.mark.parametrize("complete", [False, True])
def test_accepted_attribute_omissions_are_explicit(
    listener: socket.socket,
    monkeypatch: pytest.MonkeyPatch,
    *,
    complete: bool,
) -> None:
    """Legacy requests remain accepted while complete capture needs no warning."""
    from buildlimits import requesters
    from buildlimits.attributes import capture

    diagnostics: list[tuple[str, Priority]] = []

    def capture_diagnostic(message: str, *, priority: Priority) -> None:
        """Keep the diagnostic text and journal priority together."""
        diagnostics.append((message, priority))

    monkeypatch.setattr(requesters, "log", capture_diagnostic)
    caller = capture()
    partial_limits = caller.rlimits.copy()
    omitted = partial_limits.popitem()[0]
    supplied = (
        caller
        if complete
        else ProcessAttributes(caller.umask, caller.nice, partial_limits)
    )
    request = CompileRequest(("rustc",), "/", {}, supplied, (0,), "test")
    client = _send(listener, encode_request(request))
    with selectors.DefaultSelector() as selector:
        requests = Requests(selector, clock=lambda: 0.0)
        try:
            entry = requests.accept(listener, status=lambda: {"healthy": True})
            assert entry is not None, "legacy partial and full captures stay valid"
            assert entry.plan.rlimits == supplied.rlimits, (
                "preserve all supplied limits"
            )
            if complete:
                assert not diagnostics, "complete capture needs no warning"
            else:
                assert len(diagnostics) == 1, "one bounded diagnostic is written"
                message, priority = diagnostics[0]
                assert priority is Priority.WARNING, "partial capture is a warning"
                assert omitted in message, "identify the missing host limit"
                assert "caller attributes incomplete: 1 resource limit(s)" in message, (
                    "name the single omitted resource limit"
                )
                assert (
                    "omitted limits will inherit supervisor values if admission succeeds"
                    in message
                ), "make inheritance conditional on successful admission"
        finally:
            requests.close_all()
            client.close()


def test_partial_attribute_warning_precedes_failed_registration(
    listener: socket.socket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A warning does not imply admission when connection registration fails."""
    from buildlimits import requesters
    from buildlimits.attributes import capture
    from buildlimits.protocol import Refused

    diagnostics: list[tuple[str, Priority]] = []

    def capture_diagnostic(message: str, *, priority: Priority) -> None:
        """Record the pre-registration diagnostic and its priority."""
        diagnostics.append((message, priority))

    monkeypatch.setattr(requesters, "log", capture_diagnostic)
    caller = capture()
    partial_limits = caller.rlimits.copy()
    partial_limits.popitem()
    request = CompileRequest(
        ("rustc",),
        "/",
        {},
        ProcessAttributes(caller.umask, caller.nice, partial_limits),
        (0,),
        "test",
    )
    client = _send(listener, encode_request(request))
    with selectors.DefaultSelector() as selector:
        requests = Requests(selector, clock=lambda: 0.0)

        def fail_registration(_entry: Pending) -> None:
            """Model failure after the warning but before ownership transfer."""
            assert len(diagnostics) == 1, "warning precedes registration"
            raise OSError("selector registration failed")

        monkeypatch.setattr(requests, "_record", fail_registration)
        descriptors_before = _open_descriptors()
        try:
            entry = requests.accept(listener, status=lambda: {"healthy": True})
            assert entry is None, "a failed registration is not admitted"
            frame = recv_frame(client)
            assert frame is not None, "registration failure returns a refusal"
            response = decode_reply(frame[0])
            assert isinstance(response, Refused), "the caller receives a refusal"
            assert response.reason == "busy", "registration failure keeps its reason"
            assert _open_descriptors() == descriptors_before, (
                "the refused request reclaims its received descriptor"
            )
        finally:
            requests.close_all()
            client.close()

    assert len(diagnostics) == 1, "the incomplete-capture warning came first"
    message, priority = diagnostics[0]
    assert priority is Priority.WARNING, "the diagnostic keeps warning priority"
    assert "if admission succeeds" in message, "the warning states the condition"


def test_unreportable_inheritance_refuses_the_request(
    listener: socket.socket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unavailable diagnostic cannot silently change the caller's limits."""
    from buildlimits import requesters
    from buildlimits.protocol import Refused

    def unavailable(_message: str, *, priority: Priority) -> None:
        """Simulate a broken journal stream."""
        assert priority is Priority.WARNING, "unreportable partial capture is warning"
        raise BrokenPipeError

    monkeypatch.setattr(requesters, "log", unavailable)
    supplied = ProcessAttributes(0o022, os.getpriority(os.PRIO_PROCESS, 0), {})
    request = CompileRequest(("rustc",), "/", {}, supplied, (0,), "test")
    with _send(listener, encode_request(request)) as client:
        assert not _accept(listener), "refusal reclaims the connection and descriptor"
        frame = recv_frame(client)
        assert frame is not None, "the caller receives a refusal"
        response = decode_reply(frame[0])
        assert isinstance(response, Refused), "no admission with silent inheritance"
        assert response.reason == "attributes", "attribute failure is final"
        assert "omitted" in response.message, "explain the missing limits"
