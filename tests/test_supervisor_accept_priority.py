"""Exercise priority from supervisor configuration and request frames to launch."""

import contextlib
import dataclasses as dc
import socket

import pool_helpers
import pytest
from pytest_bdd import given, parsers, scenarios, then, when
from request_helpers import compile_request

from buildlimits import protocol, supervisor_accept
from buildlimits.config import SupervisorConfig
from buildlimits.effects import Launch
from buildlimits.pool import Token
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


@when("a library and then a proc-macro request admission", target_fixture="pool")
def _submit(
    supervisor: Supervisor, owned: contextlib.ExitStack
) -> pool_helpers.FakePool:
    """Keep both clients connected until the supervisor has selected a request."""
    pool = pool_helpers.attach_pool(supervisor)
    listener = supervisor.listener
    assert listener is not None, "the supervisor is listening"
    for kind in ("lib", "proc-macro"):
        client = owned.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        client.connect(listener.getsockname())
        argv = ("rustc", "--crate-type", kind, "lib.rs")
        request = dc.replace(compile_request(), argv=argv, label=kind)
        protocol.send_frame(client, protocol.encode_request(request))
        supervisor_accept.accept(supervisor)

    _, gating = supervisor.admission.queue
    assert supervisor.admission.priority.preferred == {gating}, (
        "only the proc-macro is preferred, even with promotion switched off"
    )
    assert pool.requested == 1, "both clients wait for the same next token"
    return pool


@when("the pool supplies one token", target_fixture="launches")
def _deliver(supervisor: Supervisor, pool: pool_helpers.FakePool) -> list[Launch]:
    """Capture launch effects at the boundary that would spawn a compiler."""
    launches: list[Launch] = []
    supervisor._effect_handlers[Launch] = launches.append
    pool.scripted.append(Token(b"a"))
    supervisor._pool_events()
    return launches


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
