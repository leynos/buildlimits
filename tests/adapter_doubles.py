"""Scripted seams for driving the compiler adapter without a supervisor.

The adapter reaches its supervisor through ``adapter.connect`` and captures
the caller's descriptors through ``adapter.descriptors``; these helpers
replace both, and supply a retry policy that never sleeps, so a test steers
a whole invocation from in-process socket pairs.

Examples
--------
>>> immediate_retry().jitter(0.0, 2.0)
2.0
"""

import contextlib
import dataclasses as dc
import os
import socket
import sys
import typing as typ

import pytest

from buildlimits import adapter, lease_offer, protocol, timing
from buildlimits.descriptors import close_all
from buildlimits.protocol import CompileRequest, decode_request

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path


@dc.dataclass(frozen=True, slots=True)
class StrictEntryExchange:
    """Keep one completed strict entry's seam evidence available to a test."""

    exit_status: int
    frame: tuple[bytes, list[int]]
    target_fd: int
    lock_fd: int
    control: socket.socket
    producer: socket.socket
    source_environment: dict[str, str]


@dc.dataclass(slots=True)
class _StrictEntryResources:
    """Hold the descriptor roles, socket pairs and original offer for one entry."""

    target_fd: int
    lock_fd: int
    control: socket.socket
    producer: socket.socket
    adapter_end: socket.socket
    supervisor_end: socket.socket
    source_environment: dict[str, str]


def _compile_request(body: bytes) -> CompileRequest:
    """Decode one compile frame or fail the calling test.

    Returns
    -------
    CompileRequest
        The decoded request.
    """
    request = decode_request(body)
    if not isinstance(request, CompileRequest):
        pytest.fail("one compile frame is sent")
    return request


def _check_strict_request_roles(
    request: CompileRequest,
    target_fds: cabc.Sequence[int],
    control: socket.socket,
    hold_only_fds: cabc.Iterable[int],
) -> None:
    """Require strict cache policy and separate hold-only descriptor roles."""
    if not request.env.keys().isdisjoint((
        lease_offer.CONTROL,
        lease_offer.LEASES,
        "RUST_CLEANUP_LEASE_FDS",
    )):
        pytest.fail("the compiler request excludes all lease markers")
    if not request.leased or request.cacheable:
        pytest.fail("strict requests bypass cache composition")
    if not set(target_fds).issubset(request.fd_targets):
        pytest.fail("each required compiler target is named")
    if set(request.fd_targets).intersection(hold_only_fds):
        pytest.fail("hold-only lease descriptors are not compiler targets")
    if control.fileno() in request.fd_targets:
        pytest.fail("the control socket is not a compiler target")


def _check_transferred_rights(
    rights: list[int], request_fds: cabc.Sequence[int], control: socket.socket
) -> None:
    """Require ordered compiler rights followed by the custody socket."""
    if len(rights) != len(request_fds) + 1:
        pytest.fail("one final control right follows each compiler target")
    for received, target_fd in zip(rights[:-1], request_fds, strict=True):
        if not os.path.samestat(os.fstat(received), os.fstat(target_fd)):
            pytest.fail("compiler target rights preserve their declared order")
    if not os.path.samestat(os.fstat(rights[-1]), os.fstat(control.fileno())):
        pytest.fail("the final transferred right is the custody socket")


def assert_strict_request(
    frame: tuple[bytes, list[int]],
    target_fds: cabc.Sequence[int],
    control: socket.socket,
    *,
    hold_only_fds: cabc.Iterable[int] = (),
) -> None:
    """Assert strict request roles and close every transferred descriptor.

    Parameters
    ----------
    frame : tuple[bytes, list[int]]
        Request body and received descriptor rights.
    target_fds : Sequence[int]
        Exact descriptors that may appear as compiler targets.
    control : socket.socket
        The final custody right, kept outside compiler targets.
    hold_only_fds : Iterable[int]
        Lease descriptors that must not become compiler targets.
    """
    body, rights = frame
    try:
        request = _compile_request(body)
        _check_strict_request_roles(request, target_fds, control, hold_only_fds)
        _check_transferred_rights(rights, request.fd_targets, control)
    finally:
        close_all(rights)
        rights.clear()


def assert_strict_entry_exchange(exchange: StrictEntryExchange) -> None:
    """Assert a strict entry's request roles and inherited descriptor state."""
    if exchange.exit_status != 0:
        pytest.fail("the supervisor's result passes through")
    _assert_consumed_handoff_flags(exchange)
    assert_strict_request(
        exchange.frame,
        (exchange.target_fd,),
        exchange.control,
        hold_only_fds=(exchange.lock_fd,),
    )
    _assert_nested_environment(exchange)


def _assert_consumed_handoff_flags(exchange: StrictEntryExchange) -> None:
    """Require both consumed producer descriptors to be close-on-exec."""
    if os.get_inheritable(exchange.lock_fd) or exchange.control.get_inheritable():
        pytest.fail("consumed lease descriptors are close-on-exec")


def _assert_nested_environment(exchange: StrictEntryExchange) -> None:
    """Require a child environment that cannot reuse consumed lease rights."""
    if os.environ.get(lease_offer.CONTROL) != f"v1:{exchange.control.fileno()}":
        pytest.fail("the adapter leaves the original control environment intact")
    if os.environ.get(lease_offer.LEASES) != f"v1:{exchange.lock_fd}":
        pytest.fail("the adapter leaves the original lease environment intact")
    if lease_offer.CONTROL in exchange.source_environment:
        pytest.fail("nested adapters cannot reuse the consumed control number")
    if lease_offer.LEASES in exchange.source_environment:
        pytest.fail("nested adapters cannot reuse the consumed lock numbers")
    if not os.get_inheritable(exchange.target_fd):
        pytest.fail("unrelated descriptor flags are preserved")
    if exchange.producer.fileno() < 0:
        pytest.fail("the producer endpoint remains open")


@contextlib.contextmanager
def strict_entry_exchange(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    entrypoint: cabc.Callable[[], int],
    argv: cabc.Sequence[str],
) -> cabc.Generator[StrictEntryExchange]:
    """Run an entry point with a real lease offer and controlled supervisor.

    For example, the rustdoc entry yields a strict request frame and a child
    environment in which the consumed lease variables are absent.

    Yields
    ------
    StrictEntryExchange
        The exit status, request frame, consumed descriptors and child environment.
    """
    with contextlib.ExitStack() as owner:
        resources = _open_strict_entry_resources(tmp_path, owner)
        _configure_strict_entry(monkeypatch, resources, argv)
        probe = tmp_path / "rustup"
        probe.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            f"if {lease_offer.CONTROL!r} in os.environ or "
            f"{lease_offer.LEASES!r} in os.environ: sys.exit(1)\n"
            "print(sys.executable)\n",
            encoding="utf-8",
        )
        probe.chmod(0o700)
        monkeypatch.setenv("BUILD_LIMITS_RUSTUP", str(probe))
        exchange = _run_strict_entry(entrypoint, resources)
        try:
            yield exchange
        finally:
            close_all(exchange.frame[1])
            exchange.frame[1].clear()


def _open_strict_entry_resources(
    tmp_path: Path, owner: contextlib.ExitStack
) -> _StrictEntryResources:
    """Open one target, lock and pair of controlled strict-entry sockets.

    Returns
    -------
    _StrictEntryResources
        The descriptors and sockets registered with the owning stack.
    """
    lock_path = tmp_path / "lease.lock"
    target_path = tmp_path / "jobserver"
    lock_path.touch()
    target_path.touch()

    target_fd = os.open(target_path, os.O_RDONLY)
    owner.callback(os.close, target_fd)
    lock_fd = os.open(lock_path, os.O_RDONLY)
    owner.callback(os.close, lock_fd)
    control, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    owner.enter_context(control)
    owner.enter_context(producer)
    adapter_end, supervisor_end = socket.socketpair()
    adapter_end.settimeout(5)
    supervisor_end.settimeout(5)
    owner.enter_context(adapter_end)
    owner.enter_context(supervisor_end)
    return _StrictEntryResources(
        target_fd,
        lock_fd,
        control,
        producer,
        adapter_end,
        supervisor_end,
        {},
    )


def _configure_strict_entry(
    monkeypatch: pytest.MonkeyPatch,
    resources: _StrictEntryResources,
    argv: cabc.Sequence[str],
) -> None:
    """Install the real-entry seams and offer one held lease descriptor."""
    should_inherit_target = True
    os.set_inheritable(resources.target_fd, should_inherit_target)
    os.set_inheritable(resources.lock_fd, should_inherit_target)
    resources.control.set_inheritable(should_inherit_target)
    monkeypatch.setenv(lease_offer.CONTROL, f"v1:{resources.control.fileno()}")
    monkeypatch.setenv(lease_offer.LEASES, f"v1:{resources.lock_fd}")
    monkeypatch.delitem(os.environ, "RUST_CLEANUP_LEASE_FDS", raising=False)
    monkeypatch.setattr(adapter.sys, "argv", list(argv))
    monkeypatch.setattr(adapter, "in_admitted_scope", lambda _env: False)
    monkeypatch.setattr(adapter, "connect", _controlled_connect(resources.adapter_end))
    monkeypatch.setattr(
        adapter, "toolchain_environment", _capture_environment(resources)
    )
    monkeypatch.setattr(
        adapter, "prepare_request_environment", _reject_ordinary_environment
    )


def _controlled_connect(channel: socket.socket) -> cabc.Callable[..., socket.socket]:
    """Return the test's supervisor socket through the connection seam.

    Returns
    -------
    Callable[..., socket.socket]
        A connection seam that yields the supplied socket.
    """

    def connect(*_args: object, **_kwargs: object) -> socket.socket:
        """Return the controlled supervisor channel.

        Returns
        -------
        socket.socket
            The test's supervisor channel.
        """
        return channel

    return connect


def _capture_environment(
    resources: _StrictEntryResources,
) -> cabc.Callable[[list[str], cabc.Mapping[str, str], str], dict[str, str]]:
    """Return an environment port that records consumed offer variables.

    Returns
    -------
    Callable[[list[str], Mapping[str, str], str], dict[str, str]]
        A port that records the input to real toolchain resolution.
    """
    toolchain = adapter.toolchain_environment

    def environment(
        argv: list[str], env: cabc.Mapping[str, str], cwd: str
    ) -> dict[str, str]:
        """Capture the environment after strict-offer cleanup.

        Returns
        -------
        dict[str, str]
            The effective toolchain environment.
        """
        resources.source_environment.update(env)
        return toolchain(argv, env, cwd)

    return environment


def _reject_ordinary_environment(*_args: object, **_kwargs: object) -> None:
    """Reject an ordinary environment request from a strict entry.

    Raises
    ------
    AssertionError
        The strict path unexpectedly prepares an ordinary request.
    """
    raise AssertionError


def _run_strict_entry(
    entrypoint: cabc.Callable[[], int], resources: _StrictEntryResources
) -> StrictEntryExchange:
    """Run the selected entry and receive its actual strict request frame.

    Returns
    -------
    StrictEntryExchange
        The entry result and its received strict request evidence.
    """
    resources.supervisor_end.sendall(
        protocol.encode_reply(protocol.Finished(exit=protocol.Exit(code=0)))
    )
    exit_status = entrypoint()
    frame = protocol.recv_frame(resources.supervisor_end)
    if frame is None:
        pytest.fail("a strict entry sends a request to the supervisor seam")
    return StrictEntryExchange(
        exit_status,
        frame,
        resources.target_fd,
        resources.lock_fd,
        resources.control,
        resources.producer,
        resources.source_environment,
    )


def immediate_retry() -> timing.RetryWait:
    """Retry at once, always choosing the longest jittered delay.

    Returns
    -------
    timing.RetryWait
        A policy whose waits return immediately, so busy retries never sleep.
    """
    return timing.RetryWait(
        clock=timing.Clock(sleep=lambda _seconds: None), jitter=lambda _low, high: high
    )


def script_adapter(
    monkeypatch: pytest.MonkeyPatch,
    connections: cabc.Iterator[socket.socket],
    capture: cabc.Callable[..., list[int]],
) -> None:
    """Route the adapter's connections and descriptor capture to test doubles.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Fixture used to replace the adapter's seams for one test.
    connections : Iterator[socket.socket]
        The client ends handed out, one per connection attempt.
    capture : Callable[..., list[int]]
        Stands in for ``inheritable_descriptors``.
    """
    monkeypatch.setattr(adapter, "connect", lambda *_args: next(connections))
    monkeypatch.setattr(adapter.descriptors, "inheritable_descriptors", capture)
