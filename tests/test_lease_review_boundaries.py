"""Check failure containment and direct custody policy at the lease boundary."""

from pathlib import Path
from unittest import mock

import pytest

from buildlimits import adapter, adapter_invocation, lease_custody, lease_offer
from buildlimits.lease_custody import CustodyRefusal
from buildlimits.metrics import Metrics


@pytest.mark.parametrize("fails", [False, True])
def test_preflight_refusal_survives_clock_failure(
    monkeypatch: pytest.MonkeyPatch, metric_sink, *, fails: bool
) -> None:
    """A working clock measures refusal and a broken clock cannot change status."""
    monkeypatch.setenv(lease_offer.LEASES, "invalid")
    clock = mock.Mock(side_effect=RuntimeError("clock") if fails else [1.0, 3.0])
    status = adapter._entry(
        rustdoc=False, metrics=Metrics(metric_sink, source="adapter"), clock=clock
    )
    assert status == adapter.FAILURE_STATUS, "the native refusal status survives"
    assert clock.called, "refusal attempts to read the supplied clock"
    if fails:
        assert not metric_sink.records, "missing timing drops only the summary"
    else:
        (record,) = metric_sink.records
        assert record["BUILD_LIMITS_WAIT_SECONDS"] == "2.000", record
        assert record["BUILD_LIMITS_FAILURE_CATEGORY"] == "invalid_offer", record


@pytest.mark.parametrize("cacheable", [False, True])
@pytest.mark.parametrize("leased", [False, True])
def test_cache_policy_excludes_every_lease(*, cacheable: bool, leased: bool) -> None:
    """Strict work bypasses caching even when the ordinary invocation opts in."""
    assert adapter_invocation.should_use_cache(
        cacheable=cacheable, has_lease=leased
    ) == (cacheable and not leased), "custody excludes detached work"


@pytest.mark.parametrize("leased", [False, True])
@pytest.mark.parametrize("control", [None, 42])
def test_arming_requires_both_roles(*, leased: bool, control: int | None) -> None:
    """Only a strict request carrying control can call the custody transport."""
    arm = mock.Mock(return_value=CustodyRefusal.TIMED_OUT)
    result = lease_custody.arm_request_custody(
        has_control=control is not None, strict=leased, arm=arm
    )
    if leased and control is not None:
        arm.assert_called_once_with()
        assert result is CustodyRefusal.TIMED_OUT, "propagate the transport refusal"
    else:
        arm.assert_not_called()
        assert result == (CustodyRefusal.REFUSED if leased else None), (
            "ordinary work skips custody and missing strict control refuses"
        )


def test_failed_lifecycle_construction_unwinds_patches() -> None:
    """A failure before Hypothesis owns the machine still closes its resources."""
    from test_lease_custody_state_machine import LeaseCustodyLifecycle

    from buildlimits import adapter

    original = adapter.connect
    started: list[LeaseCustodyLifecycle] = []

    def refuse_receive(machine: LeaseCustodyLifecycle) -> None:
        """Fail after sockets and patches become owned by the constructor."""
        started.append(machine)
        raise RuntimeError("receive")

    with mock.patch.object(
        LeaseCustodyLifecycle, "_receive_pending_request", refuse_receive
    ):
        with pytest.raises(RuntimeError, match="receive"):
            LeaseCustodyLifecycle()
    (machine,) = started
    assert adapter.connect is original, "construction removes started patches"
    assert machine.selector.get_map() is None, "construction closes the selector"
    assert not machine.slice_dir.exists(), "construction removes its temporary slice"
    assert machine.adapter_socket.fileno() == -1, (
        "construction closes adapter transport"
    )


@pytest.mark.parametrize("assert_exchange", [False, True])
def test_entry_exchange_owns_received_rights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, assert_exchange: bool
) -> None:
    """Leaving a failed or unchecked exchange closes every received copy."""
    import adapter_doubles

    def unsuccessful_entry() -> int:
        """Send the actual request before returning a failing command result."""
        exchange_status = adapter.rustc_main()
        assert exchange_status == 0, "the exchange succeeds before injection"
        return 1

    with adapter_doubles.strict_entry_exchange(
        monkeypatch, tmp_path, unsuccessful_entry, ["build-limits-rustc", "rustc"]
    ) as exchange:
        rights = tuple(exchange.frame[1])
        if assert_exchange:
            with pytest.raises(pytest.fail.Exception, match="result passes through"):
                adapter_doubles.assert_strict_entry_exchange(exchange)
    import os

    for fd in rights:
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(fd)
    assert not exchange.frame[1], "ownership empties after closing the rights"


def test_current_supervisor_accepts_legacy_compile_frame() -> None:
    """A pre-handoff adapter retains ordinary request semantics."""
    from buildlimits import protocol

    # Captured from encode_request at 357acc3f, without the length prefix.
    # A round trip through today's encoder could hide incompatible changes.
    body = (
        b'{"version": 1, "type": "compile", "argv": ["rustc", "--version"], '
        b'"cwd": "/work", "env": {}, "umask": 18, "nice": 0, "rlimits": {}, '
        b'"fd_targets": [0, 1, 2], "label": "legacy", "cacheable": false}'
    )
    request = protocol.decode_request(body)
    assert isinstance(request, protocol.CompileRequest), "retain legacy compilation"
    assert request.argv == ("rustc", "--version"), "preserve the requested command"
    assert request.fd_targets == (0, 1, 2), "preserve the legacy descriptor roles"
    assert not request.leased, "legacy requests never acquire strict custody"


@pytest.mark.parametrize("role", ["producer", "adapter"])
def test_unstarted_worker_preserves_start_failure(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    """An unstarted thread must never be joined during constructor cleanup."""
    import threading

    from test_lease_custody_state_machine import LeaseCustodyLifecycle

    from buildlimits import adapter

    original = adapter.connect
    failure = RuntimeError("worker start failed")
    start = threading.Thread.start

    def start_worker(thread: threading.Thread) -> None:
        """Only the adapter starts with the connection factory patched."""
        if (adapter.connect is original) == (role == "producer"):
            raise failure
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", start_worker)
    with pytest.raises(RuntimeError, match="worker start failed") as caught:
        LeaseCustodyLifecycle()
    assert caught.value is failure, "cleanup keeps the original startup exception"
    assert adapter.connect is original, "constructor restores the connection factory"
