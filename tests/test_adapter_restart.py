"""A supervisor restart is invisible to a build that was not yet admitted.

Before an ``Admitted`` reply no compiler has run, so a refusal as ``restarting``
and a connection that ends are both safe to answer by asking again. After it,
the compiler may have run, and losing the supervisor must still fail the build.
"""

import contextlib
import socket
import typing as typ

import pytest
from adapter_doubles import immediate_retry, script_adapter

from buildlimits import adapter
from buildlimits.metrics import Metrics
from buildlimits.protocol import (
    Admitted,
    Exit,
    Finished,
    Queued,
    Refused,
    encode_reply,
)
from buildlimits.timing import Clock, RetryWait

if typ.TYPE_CHECKING:
    from conftest import RecordingSink


RESTARTING = Refused("restarting", "the supervisor refused: restarting")
DONE = Exit(code=0)
ADMITTED_AND_DONE = [
    encode_reply(Admitted("g1", False)),
    encode_reply(Finished(DONE)),
]


def _script(
    owned: contextlib.ExitStack,
    monkeypatch: pytest.MonkeyPatch,
    scripts: list[list[bytes] | None],
) -> None:
    """Hand the adapter one connection per script, each pre-loaded with replies.

    A ``None`` script is a supervisor already gone: its peer is closed, so the
    adapter's first send meets a reset.
    """
    monkeypatch.setenv("BUILD_LIMITS_UNAVAILABLE_SECS", "30")
    pairs = [socket.socketpair() for _ in scripts]
    for (client, server), frames in zip(pairs, scripts, strict=True):
        owned.enter_context(client)
        owned.enter_context(server)
        for frame in frames or []:
            server.sendall(frame)
        if frames is None:
            server.close()
        else:
            server.shutdown(socket.SHUT_WR)
    script_adapter(monkeypatch, iter(client for client, _ in pairs), lambda exclude: [])


def _run() -> int:
    """Run one cacheable invocation without sleeping between attempts.

    Returns
    -------
    int
        The adapter's exit status.
    """
    return adapter.run(
        adapter.Invocation(["rustc"], cacheable=True), retry=immediate_retry()
    )


def test_a_restart_while_queued_is_retried_and_the_build_completes(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    progress_writer,
    progress_events,
) -> None:
    """Queued, then told to retry, then admitted by the next supervisor."""
    with contextlib.ExitStack() as owned:
        _script(
            owned,
            monkeypatch,
            [
                [encode_reply(Queued(1)), encode_reply(RESTARTING)],
                [encode_reply(Queued(0)), encode_reply(RESTARTING)],
                [
                    encode_reply(Queued(0)),
                    encode_reply(Admitted("g1", True)),
                    encode_reply(Finished(Exit(code=3))),
                ],
            ],
        )
        delays: list[float] = []
        retry = RetryWait(
            Clock(lambda: sum(delays, 0.0), delays.append), lambda _lo, hi: hi
        )
        read_reply = adapter._next_reply

        def receive(
            conn: socket.socket,
            timing: adapter.ReplyTiming,
            *,
            deadline: float | None = None,
            reader: adapter.ReplyReader | None = None,
        ) -> adapter.Reply | None:
            """Drain accepted observations before advancing the scripted reply."""
            assert progress_writer.wait(5), "preceding renderer callback completed"
            return read_reply(conn, timing, deadline=deadline, reader=reader)

        monkeypatch.setattr(adapter, "_next_reply", receive)
        status = adapter.run(
            adapter.Invocation(["rustc"], cacheable=True),
            observation=adapter.RunObservation(
                presentation=adapter.Presentation(
                    writer=progress_writer, renderer=progress_events.render
                )
            ),
            retry=retry,
        )
    assert progress_writer.wait(5), "all accepted observations completed"
    assert [event.stage for event in progress_events] == [
        "queued",
        "restarting",
        "queued",
        "restarting",
        "queued",
        "admitted",
        "finished",
    ], "one logical invocation across the restart"
    assert [event.ahead for event in progress_events[:3]] == [1, None, 0], (
        "a position belongs to a single supervisor"
    )
    assert [event.seconds for event in progress_events if event.stage == "queued"] == [
        0,
        0,
        1,
    ], "the second restart carries a full second back into the queue"
    assert status == 3, "the compiler's own status passes through after the restart"
    assert progress_writer.wait(5), "notice delivered"
    assert capfd.readouterr().err.count("the supervisor is restarting") == 1, (
        "the wait is explained to the user once"
    )


@pytest.mark.parametrize(
    "first",
    [[], [encode_reply(Queued(2))], [encode_reply(Queued(2))[:6]], None],
    ids=[
        "closed-before-any-reply",
        "closed-while-queued",
        "closed-inside-a-reply",
        "reset-while-sending",
    ],
)
def test_a_supervisor_lost_before_admission_is_retried(
    monkeypatch: pytest.MonkeyPatch, first: list[bytes] | None
) -> None:
    """A supervisor killed while the request waits is no reason to fail it."""
    with contextlib.ExitStack() as owned:
        _script(owned, monkeypatch, [first, ADMITTED_AND_DONE])
        assert _run() == 0, "the second supervisor ran the build"


def test_losing_the_supervisor_after_admission_still_fails_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The compiler may have run, so the build is never resubmitted."""
    with contextlib.ExitStack() as owned:
        _script(
            owned,
            monkeypatch,
            [[encode_reply(Queued(0)), encode_reply(Admitted("g1", False))]],
        )
        with pytest.raises(adapter.AdapterError, match="closed the connection") as lost:
            _run()
    assert not isinstance(lost.value, adapter.RestartingError), (
        "an admitted request is not a restart"
    )


def test_a_restart_retry_is_counted_in_the_invocation_summary(
    monkeypatch: pytest.MonkeyPatch, metric_sink: RecordingSink
) -> None:
    """The adapter's one summary carries how often it had to ask again."""
    with contextlib.ExitStack() as owned:
        _script(
            owned,
            monkeypatch,
            [[encode_reply(RESTARTING)], [], ADMITTED_AND_DONE],
        )
        adapter.run(
            adapter.Invocation(["rustc"], cacheable=False),
            retry=immediate_retry(),
            metrics=Metrics(metric_sink, source="adapter"),
        )
    assert len(metric_sink.records) == 1, "one terminal summary per invocation"
    record = metric_sink.records[0]
    assert record["BUILD_LIMITS_RESTART_RETRIES"] == "2", (
        "a refusal and a lost connection each cost one fresh attempt"
    )
    assert record["BUILD_LIMITS_BUSY_RETRIES"] == "0", "restarts are not pressure"
