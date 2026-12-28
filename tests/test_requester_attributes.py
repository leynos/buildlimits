"""Tests for partial process attributes at requester admission."""

import socket
import typing as typ

import pytest
from test_requester_helpers import (
    DiagnosticRecorder,
    open_descriptors,
    receive_refusal,
    request_table,
    send_with_descriptor,
)
from test_users_guide_examples import (
    PARTIAL_LIMIT_REFUSAL,
    PARTIAL_LIMITS_GUIDE,
    marked_example,
)

from buildlimits.attributes import ProcessAttributes, capture
from buildlimits.journal_priority import Priority
from buildlimits.protocol import (
    CompileRequest,
    encode_request,
)
from buildlimits.request_observation import RequestObservation
from buildlimits.request_validation import CompileContext

if typ.TYPE_CHECKING:
    from conftest import RecordingSink

    from buildlimits.metrics import Metrics
    from buildlimits.requesters import Pending


def _accept_compile_request(
    listener: socket.socket,
    supplied: ProcessAttributes,
    observation: RequestObservation,
) -> Pending | None:
    """Admit one test request and reclaim any accepted resources."""
    request = CompileRequest(("rustc",), "/", {}, supplied, (0,), "test")
    with (
        send_with_descriptor(listener, encode_request(request)),
        request_table(observation) as requests,
    ):
        return requests.accept(listener, status=lambda: {"healthy": True})


def _omit_two_limits(
    caller: ProcessAttributes,
) -> tuple[ProcessAttributes, tuple[str, ...]]:
    """Build a legacy request omitting two names in stable order."""
    supplied_limits = caller.rlimits.copy()
    omitted = tuple(sorted(supplied_limits)[:2])
    assert len(omitted) == 2, "the test sample has two supported resource limits"
    for name in omitted:
        del supplied_limits[name]
    partial = ProcessAttributes(caller.umask, caller.nice, supplied_limits)
    return partial, omitted


def _assert_no_default_diagnostic(capsys: pytest.CaptureFixture[str]) -> None:
    """Require an injected writer to own the warning output."""
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", ""), (
        "registration must route diagnostics only through the injected writer"
    )


def test_partial_attribute_warning_uses_injected_observation(
    listener: socket.socket,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One sorted WARNING names omissions and uses the injected sample."""
    diagnostics = DiagnosticRecorder()
    caller = capture()
    supplied, omitted = _omit_two_limits(caller)
    context = CompileContext(caller.nice, caller.rlimits)
    samples: list[CompileContext] = []

    def sample_context() -> CompileContext:
        """Supply the one process sample used during this admission."""
        samples.append(context)
        return context

    observation = RequestObservation(
        diagnostic_writer=diagnostics,
        context_sample=sample_context,
    )
    entry = _accept_compile_request(listener, supplied, observation)

    assert entry is not None, "legacy partial capture remains accepted"
    assert entry.plan.rlimits == supplied.rlimits, "preserve all supplied limits"
    assert samples == [context], "admission samples the process once"
    message = diagnostics.only_warning()
    _assert_no_default_diagnostic(capsys)
    assert f"2 resource limit(s): {', '.join(omitted)}" in message, (
        "name the sorted omitted resource limits"
    )
    assert "if admission succeeds" in message, "inheritance is conditional"


def test_complete_attribute_capture_emits_no_warning(
    listener: socket.socket, capsys: pytest.CaptureFixture[str]
) -> None:
    """Complete capture needs neither an injected nor default warning."""
    caller = capture()
    diagnostics = DiagnosticRecorder()

    observation = RequestObservation(
        diagnostic_writer=diagnostics,
        context_sample=lambda: CompileContext(caller.nice, caller.rlimits),
    )

    entry = _accept_compile_request(listener, caller, observation)

    assert entry is not None, "complete capture remains accepted"
    assert entry.plan.rlimits == caller.rlimits, "complete limits are preserved"
    assert not diagnostics.records, "complete capture has no omitted limits"
    _assert_no_default_diagnostic(capsys)


def test_partial_attribute_warning_uses_default_writer(
    listener: socket.socket, capsys: pytest.CaptureFixture[str]
) -> None:
    """An absent diagnostic port keeps the standard warning writer."""
    caller = capture()
    supplied, omitted = _omit_two_limits(caller)
    observation = RequestObservation(
        context_sample=lambda: CompileContext(caller.nice, caller.rlimits)
    )

    entry = _accept_compile_request(listener, supplied, observation)
    written = capsys.readouterr().err

    assert entry is not None, "legacy partial capture remains accepted"
    assert "build-limits-supervisor: " in written, "the default writer remains active"
    assert f"2 resource limit(s): {', '.join(omitted)}" in written, (
        "the warning names omissions in stable order"
    )
    assert "if admission succeeds" in written, "inheritance is conditional"


def test_partial_attribute_warning_precedes_failed_registration(
    listener: socket.socket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A warning does not imply admission when connection registration fails."""
    diagnostics = DiagnosticRecorder()

    caller = capture()
    context = CompileContext(caller.nice, caller.rlimits)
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
    observation = RequestObservation(
        diagnostic_writer=diagnostics,
        context_sample=lambda: context,
    )
    with (
        send_with_descriptor(listener, encode_request(request)) as client,
        request_table(observation) as requests,
    ):

        def fail_registration(_entry: Pending) -> None:
            """Model failure after the warning but before ownership transfer."""
            diagnostics.only_warning()
            raise OSError("selector registration failed")

        monkeypatch.setattr(requests, "_record", fail_registration)
        descriptors_before = open_descriptors()
        response = receive_refusal(requests, listener, client)
        assert response.reason == "busy", "registration failure keeps its reason"
        assert open_descriptors() == descriptors_before, (
            "the refused request reclaims its received descriptor"
        )

    message = diagnostics.only_warning()
    assert "if admission succeeds" in message, "the warning states the condition"


@pytest.mark.parametrize("fail_metric_transport", [False, True])
def test_unreportable_inheritance_refuses_the_request(
    listener: socket.socket,
    telemetry: tuple[Metrics, RecordingSink],
    monkeypatch: pytest.MonkeyPatch,
    fail_metric_transport: bool,
) -> None:
    """An unavailable diagnostic cannot silently change the caller's limits."""
    metrics, metric_sink = telemetry

    def unavailable(message: str, *, priority: Priority) -> None:
        """Simulate a broken journal stream."""
        assert "RLIMIT_NOFILE" in message, "identify the affected limit"
        assert priority is Priority.WARNING, "unreportable partial capture is warning"
        raise BrokenPipeError

    metric_attempts: list[str] = []
    if fail_metric_transport:

        def fail_metric(event: str, **_fields: object) -> bool:
            """Model a metrics transport that fails before accepting the record."""
            metric_attempts.append(event)
            assert event == "request_finished", "the refusal record is attempted"
            raise OSError("metrics transport unavailable")

        monkeypatch.setattr(metrics, "emit", fail_metric)

    supplied = ProcessAttributes(0o022, 0, {})
    request = CompileRequest(("rustc",), "/", {}, supplied, (0,), "test")
    context = CompileContext(0, {"RLIMIT_NOFILE": (64, 128)})
    observation = RequestObservation(
        metrics=metrics,
        diagnostic_writer=unavailable,
        context_sample=lambda: context,
    )
    with (
        send_with_descriptor(listener, encode_request(request)) as client,
        request_table(observation) as requests,
    ):
        descriptors_before = open_descriptors()
        response = receive_refusal(requests, listener, client)
        assert response.reason == "attributes", "attribute failure is final"
        assert response.message == marked_example(
            PARTIAL_LIMIT_REFUSAL, "plaintext", guide=PARTIAL_LIMITS_GUIDE
        ), "the refusal response matches the guide's loaded example"
        assert open_descriptors() == descriptors_before, (
            "warning failure closes received descriptors"
        )

    records = metric_sink.of_event("request_finished")
    if fail_metric_transport:
        assert metric_attempts == ["request_finished"], (
            "failed metric transport is called exactly once"
        )
        assert not records, (
            "failed metric transport cannot guarantee a delivered record"
        )
    else:
        assert len(records) == 1, (
            "one refused request emits one metric when transport works"
        )
        assert records[0]["BUILD_LIMITS_REASON"] == "attributes", (
            "the refusal metric keeps the attribute reason"
        )
