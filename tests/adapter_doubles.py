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

import os
import typing as typ

import pytest

from buildlimits import adapter
from buildlimits.protocol import CompileRequest, decode_request
from buildlimits.timing import Clock, RetryWait

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import socket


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
        for fd in rights:
            os.close(fd)


def immediate_retry() -> RetryWait:
    """Retry at once, always choosing the longest jittered delay.

    Returns
    -------
    RetryWait
        A policy whose waits return immediately, so busy retries never sleep.
    """
    return RetryWait(
        clock=Clock(sleep=lambda _seconds: None), jitter=lambda _low, high: high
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
