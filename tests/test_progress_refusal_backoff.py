"""Real refusal frames preserve progress throughout admission backoff."""

import pytest


@pytest.mark.parametrize("reason", ["busy", "restarting"])
def test_immediate_refusals_keep_waiting_pulses(
    reason: str,
    progress_events,
    capfd,
    progress_writer,
) -> None:
    """Backoff alone spans several pulse deadlines despite instantly ready replies."""
    from buildlimits import adapter
    from buildlimits.timing import Clock, RetryWait

    delays: list[float] = []
    env = {"BUILD_LIMITS_UNAVAILABLE_SECS": "1.1", "BUILD_LIMITS_HEARTBEAT_SECS": "0.1"}

    def synchronized_sleep(delay: float) -> None:
        """Drain the last callback before advancing the synthetic clock."""
        assert progress_writer.wait(5), "previous callback completed"
        delays.append(delay)

    retry = RetryWait(
        Clock(lambda: sum(delays, 0.0), synchronized_sleep), lambda _lo, hi: hi
    )
    import socket

    from buildlimits.protocol import Refused, encode_reply

    servers = []

    def connect(*_args: object) -> socket.socket:
        """Refuse each actual framed request through a fresh connection."""
        client, server = socket.socketpair()
        servers.append(server)
        server.sendall(encode_reply(Refused(reason, reason)))
        return client

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(adapter, "connect", connect)
        monkeypatch.setattr(
            adapter.descriptors, "inheritable_descriptors", lambda **_kwargs: []
        )
        try:
            with pytest.raises(adapter.AdapterError):
                adapter.run(
                    adapter.Invocation(["rustc"], cacheable=False, env=env),
                    observation=adapter.RunObservation(
                        presentation=adapter.Presentation(
                            writer=progress_writer, renderer=progress_events.render
                        )
                    ),
                    retry=retry,
                )
        finally:
            for server in servers:
                server.close()
    assert max(delays) <= 0.101, "backoff wakes at the next pulse"
    assert progress_writer.wait(5), "all accepted observations completed"
    stages = [event.stage for event in progress_events]
    assert stages.count("waiting") >= 9, "pulse through backoff"
    seconds = [event.seconds for event in progress_events if event.stage == "waiting"]
    assert seconds == sorted(seconds), "no retry resets the waiting clock"
    assert seconds[-1] == 1, "the last pulse includes the full second of backoff"
    assert stages.count(reason) > 1, "distinct retries remain observable"
    assert progress_writer.wait(5), "notice delivered"
    assert capfd.readouterr().err.count("retrying admission") == 1, "one notice"
