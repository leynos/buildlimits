"""Exercise buildlimits.supervisor_accept with real requester frames.

Check that listener failures preserve queue state and accepted requests
reach the configured admission policy in arrival order.
"""

import contextlib
import dataclasses as dc
import errno
import socket

import pytest
from pytest_bdd import given, parsers, scenarios, then, when
from request_helpers import compile_request

from buildlimits import protocol, supervisor_accept
from buildlimits.admission import Admission, CachePermission
from buildlimits.config import SupervisorConfig
from buildlimits.effects import Launch
from buildlimits.supervisor import Supervisor

scenarios("features/priority_admission.feature")


@pytest.mark.parametrize(("mode", "expected"), [("gating", 3), ("off", 0)])
def test_supervisor_applies_the_effective_bound(mode: str, expected: int) -> None:
    """The configured limit reaches the supervisor's queue only when enabled."""
    settings = SupervisorConfig(
        cache_mode="direct", admission_priority=mode, priority_max_bypass=3
    )
    with contextlib.closing(Supervisor(settings)) as supervisor:
        assert supervisor.admission.priority.max_bypass == expected, (
            "the switch controls the effective bypass limit"
        )


@given(
    parsers.parse("a supervisor with priority {mode} and a bypass limit of {limit:d}"),
    target_fixture="supervisor",
)
def _listening_supervisor(
    owned: contextlib.ExitStack, mode: str, limit: int
) -> Supervisor:
    """Use a private Linux autobound socket to avoid filesystem path limits."""
    settings = SupervisorConfig(
        cache_mode="direct", admission_priority=mode, priority_max_bypass=limit
    )
    supervisor = owned.enter_context(contextlib.closing(Supervisor(settings)))
    supervisor.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    supervisor.listener.bind("")
    supervisor.listener.listen()
    return supervisor


@when("a library and then a proc-macro request admission")
def _submit(supervisor: Supervisor, owned: contextlib.ExitStack) -> None:
    """Keep both clients connected until the supervisor has selected a request."""
    listener = supervisor.listener
    assert listener is not None, "the supervisor is listening"
    for kind in ("lib", "proc-macro"):
        client = owned.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        client.connect(listener.getsockname())
        argv = ("rustc", "--crate-type", kind, "lib.rs")
        request = dc.replace(compile_request(), argv=argv, label=kind)
        protocol.send_frame(client, protocol.encode_request(request))
        supervisor_accept.accept(
            lambda: supervisor.requests.accept(listener, supervisor.status),
            lambda number: pytest.fail(f"unexpected descriptor pressure {number}"),
            supervisor.admission,
        )


@when("the pool supplies one token", target_fixture="launches")
def _deliver(supervisor: Supervisor) -> list[Launch]:
    """Deliver one token at the public admission boundary."""
    effects = supervisor.admission.token_arrived(
        b"a", cache_permitted=CachePermission.PERMITTED
    )
    return [effect for effect in effects if isinstance(effect, Launch)]


@then(
    parsers.parse(
        "the {first} compile launches and the {waiting} compile remains queued"
    )
)
def _order(
    supervisor: Supervisor, launches: list[Launch], first: str, waiting: str
) -> None:
    """Check that one compile launches and the other stays queued."""
    pending = supervisor.requests.pending
    assert [pending[item.request_id].request.label for item in launches] == [first], (
        "only the selected compile launches"
    )
    queued = [pending[rid].request.label for rid in supervisor.admission.queue]
    assert queued == [waiting], "the other compile keeps its place"


@pytest.mark.parametrize(
    "number", [errno.EAGAIN, errno.EWOULDBLOCK, errno.EMFILE, errno.ENFILE]
)
def test_temporary_listener_errors(number: int) -> None:
    """Only descriptor exhaustion pauses the listener."""
    paused: list[int] = []
    admission = Admission()

    def unavailable() -> None:
        """Simulate a temporary listener failure."""
        raise OSError(number, "accept failed")

    effects = supervisor_accept.accept(unavailable, paused.append, admission)

    expected = [number] if number in {errno.EMFILE, errno.ENFILE} else []
    assert paused == expected, "pause only for descriptor pressure"
    assert not effects, "no effects without a request"
    assert not admission.queue, "no phantom request"


def test_permanent_listener_errors_propagate() -> None:
    """The supervisor must see the original listener failure."""
    failure = OSError(errno.EBADF, "closed listener")
    paused: list[int] = []

    def closed() -> None:
        """Simulate a closed descriptor."""
        raise failure

    with pytest.raises(OSError, match="closed listener") as caught:
        supervisor_accept.accept(closed, paused.append, Admission())
    assert caught.value is failure, "preserve the listener error"
    assert not paused, "a permanent failure cannot be retried as pressure"
