"""Exercise strict lease offers at the adapter and supervisor socket seam."""

import contextlib
import errno
import os
import pathlib
import socket
import typing as typ

import adapter_doubles
import pytest

from buildlimits import (
    adapter,
    adapter_execution,
    adapter_invocation,
    adapter_metrics,
    protocol,
)
from buildlimits.adapter_metrics import AdapterMetrics
from buildlimits.lease_offer import CONTROL, LEASES
from buildlimits.metrics import Metrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from conftest import RecordingSink


def _raising_mock(error: Exception) -> cabc.Callable[..., object]:
    """Build a double that raises its supplied exception when called.

    Examples
    --------
    ``_raising_mock(OSError("unavailable"))`` fails when the adapter reaches
    the patched boundary.
    """
    from unittest import mock

    return mock.Mock(side_effect=error)


def _record_adapter_metrics(
    monkeypatch: pytest.MonkeyPatch, metric_sink: RecordingSink
) -> None:
    """Route early adapter summaries through one validating record sink."""

    def recording_summary(
        clock: cabc.Callable[[], float], started: float
    ) -> AdapterMetrics:
        """Build the real summary over the test's bounded sink."""
        return AdapterMetrics(
            clock,
            started,
            Metrics(metric_sink, source="adapter"),
        )

    monkeypatch.setattr(adapter_execution, "AdapterMetrics", recording_summary)
    monkeypatch.setattr(adapter_metrics, "AdapterMetrics", recording_summary)


def _inject_send_pressure(
    monkeypatch: pytest.MonkeyPatch, send_attempts: list[int]
) -> None:
    """Reject the real descriptor-send boundary with Linux's pressure errno."""

    def refuse_send(
        _sock: socket.socket,
        _buffers: cabc.Sequence[bytes],
        _fds: list[int],
    ) -> int:
        """Inject pressure before any request bytes are transferred."""
        send_attempts.append(1)
        raise OSError(errno.ETOOMANYREFS, "injected in-flight pressure")

    monkeypatch.setattr(socket, "send_fds", refuse_send)
    monkeypatch.setattr(
        adapter.descriptors, "inheritable_descriptors", lambda **_kwargs: []
    )


def _script_strict_refusal(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    supervisor_end: socket.socket,
    send_attempts: list[int],
) -> None:
    """Prepare one supervisor or descriptor-pressure refusal at its seam."""
    match failure:
        case "busy-reply":
            supervisor_end.sendall(
                protocol.encode_reply(
                    protocol.Refused(reason="busy", message="descriptor pressure")
                )
            )
        case "restart-reply":
            supervisor_end.sendall(
                protocol.encode_reply(
                    protocol.Refused(reason="restarting", message="supervisor restart")
                )
            )
        case "supervisor-lost":
            supervisor_end.close()
        case "send-pressure":
            _inject_send_pressure(monkeypatch, send_attempts)
        case _:
            raise AssertionError(f"unknown strict failure: {failure}")


@pytest.fixture
def offer_test_resources(
    tmp_path: pathlib.Path, metric_sink: RecordingSink
) -> tuple[pathlib.Path, RecordingSink]:
    """Group the temporary offer path and metric recorder for entry tests."""
    return tmp_path, metric_sink


@pytest.mark.parametrize(
    ("entrypoint", "argv"),
    [
        pytest.param(adapter.rustc_main, ["build-limits-rustc", "rustc"], id="rustc"),
        pytest.param(
            adapter.rustdoc_main,
            ["build-limits-rustdoc", "src/lib.rs"],
            id="rustdoc",
        ),
    ],
)
def test_entrypoints_send_a_strict_request_with_only_the_control_role(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    entrypoint: cabc.Callable[[], int],
    argv: list[str],
) -> None:
    """Both compiler entry points forward the validated hold-only handoff."""
    with adapter_doubles.strict_entry_exchange(
        monkeypatch,
        tmp_path,
        entrypoint,
        argv,
    ) as exchange:
        adapter_doubles.assert_strict_entry_exchange(exchange)


@pytest.mark.parametrize(
    "offer_case",
    [
        pytest.param(("invalid", "invalid_offer"), id="invalid-input"),
        pytest.param(
            ("unconnected", "custodian_unavailable"), id="unconnected-control"
        ),
        pytest.param(
            ("unavailable", "custodian_unavailable"), id="unavailable-control-right"
        ),
        pytest.param(
            ("descriptor-unavailable", "descriptor_unavailable"),
            id="descriptor-flags",
        ),
    ],
)
def test_entry_distinguishes_invalid_and_unavailable_offers(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    offer_case: tuple[str, str],
    offer_test_resources: tuple[pathlib.Path, RecordingSink],
) -> None:
    """Fixed diagnostics distinguish malformed input from kernel unavailability."""
    tmp_path, metric_sink = offer_test_resources
    kind, expected_category = offer_case
    with contextlib.ExitStack() as resources:
        monkeypatch.delenv(CONTROL, raising=False)
        monkeypatch.delenv(LEASES, raising=False)
        if kind == "invalid":
            monkeypatch.setenv(LEASES, "v2:3")
        else:
            lock_path = tmp_path / "lease.lock"
            lock_path.touch()
            lease_fd = os.open(lock_path, os.O_RDONLY)
            resources.callback(os.close, lease_fd)
            monkeypatch.setenv(LEASES, f"v1:{lease_fd}")
            if kind == "unavailable":
                monkeypatch.setenv(CONTROL, "v1:2147483647")
            elif kind == "unconnected":
                control = resources.enter_context(
                    socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                )
                monkeypatch.setenv(CONTROL, f"v1:{control.fileno()}")
            else:
                control, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
                resources.enter_context(control)
                resources.enter_context(producer)
                monkeypatch.setenv(CONTROL, f"v1:{control.fileno()}")

                monkeypatch.setattr(
                    adapter_invocation,
                    "mark_handoff_close_on_exec",
                    _raising_mock(OSError("descriptor flags are unavailable")),
                )

        _record_adapter_metrics(monkeypatch, metric_sink)
        monkeypatch.setattr(adapter.sys, "argv", ["build-limits-rustc", "rustc"])
        connected: list[bool] = []

        def connect(*_args: object, **_kwargs: object) -> socket.socket:
            """Record any unexpected request and fail at the seam."""
            connected.append(True)
            raise AssertionError("invalid offers must not reach the supervisor")

        monkeypatch.setattr(adapter, "connect", connect)

        assert adapter.rustc_main() == adapter.FAILURE_STATUS, (
            "an invalid or unavailable offer stops before admission"
        )
        expected = {
            "invalid": "build-limits: invalid resource lease offer\n",
            "unavailable": "build-limits: resource lease custodian unavailable\n",
            "unconnected": "build-limits: resource lease custodian unavailable\n",
            "descriptor-unavailable": (
                "build-limits: resource lease descriptors unavailable\n"
            ),
        }[kind]
        assert capsys.readouterr().err == expected, (
            "the diagnostic is fixed and bounded"
        )
        assert not connected, "no request was sent for a rejected offer"
        assert metric_sink.records[0]["BUILD_LIMITS_FAILURE_CATEGORY"] == (
            expected_category
        ), "the adapter reports only the fixed rejection category"
        assert str(tmp_path) not in str(metric_sink.records[0]), (
            "rejection metrics contain no paths"
        )


@pytest.mark.parametrize("offer", ["v2:3", "v1:03"], ids=["version", "leading-zero"])
def test_rustdoc_entry_rejects_invalid_offer_before_resolution_or_connection(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    metric_sink: RecordingSink,
    offer: str,
) -> None:
    """Reject malformed rustdoc offers before resolving or connecting."""
    _record_adapter_metrics(monkeypatch, metric_sink)
    monkeypatch.delenv(CONTROL, raising=False)
    monkeypatch.setenv(LEASES, offer)
    monkeypatch.setattr(adapter.sys, "argv", ["build-limits-rustdoc", "src/lib.rs"])
    monkeypatch.setattr(
        adapter,
        "resolve_rustdoc",
        _raising_mock(AssertionError("invalid offers stop before rustdoc resolution")),
    )
    monkeypatch.setattr(
        adapter,
        "connect",
        _raising_mock(AssertionError("invalid offers stop before supervisor connect")),
    )

    assert adapter.rustdoc_main() == adapter.FAILURE_STATUS, (
        "malformed rustdoc offers fail before admission"
    )
    assert capsys.readouterr().err == "build-limits: invalid resource lease offer\n", (
        "rustdoc reports the fixed diagnostic"
    )
    assert metric_sink.records[0]["BUILD_LIMITS_FAILURE_CATEGORY"] == "invalid_offer", (
        "the rejection uses the bounded category"
    )


def test_nested_strict_offer_records_a_fixed_refusal_category(
    monkeypatch: pytest.MonkeyPatch,
    metric_sink,
) -> None:
    """A nested handoff refusal is counted without recording descriptor data."""
    control, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    _record_adapter_metrics(monkeypatch, metric_sink)
    monkeypatch.setattr(adapter, "in_admitted_scope", lambda _env: True)
    monkeypatch.setattr(
        adapter,
        "toolchain_environment",
        lambda _argv, env, _cwd: dict(env),
    )
    clock_calls = 0

    def clock() -> float:
        """Provide deterministic timestamps for the nested refusal summary."""
        nonlocal clock_calls
        clock_calls += 1
        return float(clock_calls)

    try:
        status = adapter._main(
            ["rustc", "x.rs"],
            cacheable=True,
            options=adapter.MainOptions(control=control.fileno(), clock=clock),
        )

        assert status == adapter.FAILURE_STATUS, "a nested strict handoff is refused"
        record = metric_sink.records[0]
        assert record["BUILD_LIMITS_OUTCOME"] == "refused", "refusal is terminal"
        assert record["BUILD_LIMITS_FAILURE_CATEGORY"] == "nested_lease_refused", (
            "the nested offer has one fixed category"
        )
        assert clock_calls == 2, "nested refusal timing uses the injected clock"
        assert record["BUILD_LIMITS_WAIT_SECONDS"] == "1.000", (
            "injected clock timestamps the short refusal summary"
        )
        assert "nested lease handoff refused" not in str(record), (
            "raw diagnostics are excluded"
        )
    finally:
        control.close()
        producer.close()


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            ("busy-reply", adapter.BusyError, "busy_refused", None),
            id="busy-reply",
        ),
        pytest.param(
            ("send-pressure", adapter.BusyError, "busy_refused", None),
            id="send-pressure",
        ),
        pytest.param(
            ("restart-reply", adapter.RestartingError, "restarting", "restart_refusal"),
            id="restart-reply",
        ),
        pytest.param(
            (
                "supervisor-lost",
                adapter.RestartingError,
                "restarting",
                "supervisor_unavailable",
            ),
            id="supervisor-lost",
        ),
    ],
)
def test_strict_refusal_records_one_bounded_terminal_outcome(
    monkeypatch: pytest.MonkeyPatch,
    metric_sink,
    case: tuple[str, type[Exception], str, str | None],
) -> None:
    """Busy and restart refusals are distinct and never retry in strict mode."""
    failure, expected_error, expected_outcome, expected_category = case
    adapter_end, supervisor_end = socket.socketpair()
    control, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    connections = 0
    send_attempts: list[int] = []

    def connect(*_args: object, **_kwargs: object) -> socket.socket:
        """Return the controlled supervisor channel."""
        nonlocal connections
        connections += 1
        return adapter_end

    monkeypatch.setattr(adapter, "connect", connect)

    monkeypatch.setattr(
        adapter_execution,
        "_retry_request",
        _raising_mock(AssertionError("strict refusals do not retry")),
    )
    _script_strict_refusal(monkeypatch, failure, supervisor_end, send_attempts)

    try:
        with pytest.raises(expected_error):
            adapter.run_strict_once(
                adapter.Invocation(["rustc", "x.rs"], cacheable=False, env={}),
                control=control.fileno(),
                metrics=Metrics(metric_sink, source="adapter"),
            )

        record = metric_sink.records[0]
        assert record["BUILD_LIMITS_OUTCOME"] == expected_outcome, (
            "the adapter distinguishes busy and restart endings"
        )
        assert connections == 1, "a strict failure makes exactly one connection"
        if failure == "send-pressure":
            assert len(send_attempts) == 1, (
                "strict descriptor pressure makes one send attempt"
            )
        assert record.get("BUILD_LIMITS_FAILURE_CATEGORY") == expected_category, (
            "strict refusals carry only their expected fixed category"
        )
        assert "supervisor restart" not in str(record), "raw refusal text stays out"
    finally:
        adapter_end.close()
        supervisor_end.close()
        control.close()
        producer.close()
