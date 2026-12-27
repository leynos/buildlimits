"""Exercise strict lease offers at the adapter and supervisor socket seam."""

import os
import socket
import typing as typ
from pathlib import Path

import pytest
from adapter_doubles import assert_strict_request

from buildlimits import adapter, protocol
from buildlimits.lease_custody import CONTROL, LEASES
from buildlimits.metrics import Metrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def test_entry_sends_a_strict_request_with_only_the_control_role(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real entry path forwards the hold-only socket after target rights."""
    lock_path = tmp_path / "lease.lock"
    target_path = tmp_path / "jobserver"
    lock_path.touch()
    target_path.touch()
    target = os.open(target_path, os.O_RDONLY)
    lock = os.open(lock_path, os.O_RDONLY)
    control, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    adapter_end, supervisor_end = socket.socketpair()
    source_environment: dict[str, str] = {}

    def connect(
        _path: Path, _deadline: float, _heartbeat: object, _dialler: object
    ) -> socket.socket:
        """Return the controlled supervisor channel."""
        return adapter_end

    def environment(
        _argv: list[str], env: cabc.Mapping[str, str], _cwd: str
    ) -> dict[str, str]:
        """Capture the environment after entry cleanup."""
        source_environment.update(env)
        return dict(env)

    try:
        os.set_inheritable(target, True)
        monkeypatch.setenv(CONTROL, f"v1:{control.fileno()}")
        monkeypatch.setenv(LEASES, f"v1:{lock}")
        monkeypatch.delenv("RUST_CLEANUP_LEASE_FDS", raising=False)
        monkeypatch.setattr(adapter.sys, "argv", ["build-limits-rustc", "rustc"])
        monkeypatch.setattr(adapter, "in_admitted_scope", lambda _env: False)
        monkeypatch.setattr(adapter, "connect", connect)
        monkeypatch.setattr(adapter, "toolchain_environment", environment)
        monkeypatch.setattr(
            adapter,
            "prepare_request_environment",
            pytest.fail,
        )
        supervisor_end.sendall(
            protocol.encode_reply(protocol.Finished(exit=protocol.Exit(code=0)))
        )

        assert adapter.rustc_main() == 0, "the supervisor's result passes through"

        frame = protocol.recv_frame(supervisor_end)
        assert frame is not None, "the request reaches the supervisor seam"
        assert_strict_request(frame, (target,), control, hold_only_fds=(lock,))

        assert CONTROL not in source_environment and LEASES not in source_environment, (
            "nested adapters cannot reuse the consumed descriptor numbers"
        )
        assert not os.get_inheritable(lock), "the producer's lock copy is close-on-exec"
        assert not control.get_inheritable(), (
            "the private control copy is close-on-exec"
        )
        assert os.get_inheritable(target), "unrelated descriptor flags are preserved"
        assert producer.fileno() >= 0, "the producer endpoint remains open"
    finally:
        os.close(target)
        os.close(lock)
        control.close()
        producer.close()
        adapter_end.close()
        supervisor_end.close()


@pytest.mark.parametrize(
    "kind",
    ["invalid", "unavailable"],
    ids=["invalid-input", "unavailable-control-right"],
)
def test_entry_distinguishes_invalid_and_unavailable_offers(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    kind: str,
) -> None:
    """Fixed diagnostics distinguish malformed input from kernel unavailability."""
    monkeypatch.delenv(CONTROL, raising=False)
    monkeypatch.delenv(LEASES, raising=False)
    lease_fd: int | None = None
    if kind == "invalid":
        monkeypatch.setenv(LEASES, "v2:3")
    else:
        lock_path = tmp_path / "lease.lock"
        lock_path.touch()
        lease_fd = os.open(lock_path, os.O_RDONLY)
        monkeypatch.setenv(LEASES, f"v1:{lease_fd}")
        monkeypatch.setenv(CONTROL, "v1:2147483647")
    monkeypatch.setattr(adapter.sys, "argv", ["build-limits-rustc", "rustc"])
    connected: list[bool] = []

    def connect(*_args: object, **_kwargs: object) -> socket.socket:
        """Record any unexpected request and fail at the seam."""
        connected.append(True)
        raise AssertionError("invalid offers must not reach the supervisor")

    monkeypatch.setattr(adapter, "connect", connect)

    try:
        assert adapter.rustc_main() == adapter.FAILURE_STATUS, (
            "an invalid or unavailable offer stops before admission"
        )
        expected = (
            "build-limits: invalid resource lease offer\n"
            if kind == "invalid"
            else "build-limits: resource lease custodian unavailable\n"
        )
        assert capsys.readouterr().err == expected, (
            "the diagnostic is fixed and bounded"
        )
        assert not connected, "no request was sent for a rejected offer"
    finally:
        if lease_fd is not None:
            os.close(lease_fd)


@pytest.mark.parametrize(
    "failure", ["reply", "send"], ids=["busy-reply", "send-pressure"]
)
def test_strict_busy_failure_records_refused_outcome(
    monkeypatch: pytest.MonkeyPatch,
    metric_sink,
    failure: str,
) -> None:
    """Both strict busy refusals finish with the bounded refused outcome."""
    adapter_end, supervisor_end = socket.socketpair()
    control, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)

    def connect(*_args: object, **_kwargs: object) -> socket.socket:
        """Return the controlled supervisor channel."""
        return adapter_end

    monkeypatch.setattr(adapter, "connect", connect)
    if failure == "reply":
        supervisor_end.sendall(
            protocol.encode_reply(
                protocol.Refused(reason="busy", message="descriptor pressure")
            )
        )
    else:

        def refuse_send(*_args: object, **_kwargs: object) -> None:
            """Represent descriptor-send pressure before request recording."""
            raise adapter.BusyError("descriptor pressure")

        monkeypatch.setattr(adapter, "send_compile_request", refuse_send)

    try:
        with pytest.raises(adapter.BusyError, match="descriptor pressure"):
            adapter.run_strict_once(
                adapter.Invocation(["rustc", "x.rs"], cacheable=False, env={}),
                control=control.fileno(),
                metrics=Metrics(metric_sink, source="adapter"),
            )

        assert metric_sink.records[0]["BUILD_LIMITS_OUTCOME"] == "refused", (
            "a strict busy refusal is recorded as terminal refusal"
        )
    finally:
        adapter_end.close()
        supervisor_end.close()
        control.close()
        producer.close()
