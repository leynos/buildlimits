"""Shared schedule-offer recording and stepped clocks for progress tests."""

import dataclasses
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import socket

    from buildlimits import adapter_observation
    from buildlimits import metrics as metric_ports


from buildlimits.heartbeat_writer import Delivery, ProgressWriter


@dataclasses.dataclass(slots=True)
class ProgressClock:
    """Advance each observation while exposing the last timestamp.

    For example, ProgressClock(step=0.2) yields 0.2 on its first call.
    """

    step: float = 1.0
    time: float = 0.0

    def __call__(self) -> float:
        """Advance one step and return the new observation timestamp.

        Returns
        -------
        float
            The current synthetic monotonic time.
        """
        self.time += self.step
        return self.time


class RecordingWriter(ProgressWriter):
    """Collect schedule offers independently of the transport's drop policy."""

    def __init__(self) -> None:
        """Record all offered lines synchronously."""
        super().__init__(None)
        self.lines: list[str] = []

    def report(self, line: str | None, *, notice: bool = False) -> Delivery:
        """Accept each scheduled pulse and one-time notice.

        Returns
        -------
        Delivery
            Submission status for the adapter's notice policy.
        """
        if line is None:
            return Delivery.DROPPED
        self.lines.append(line)
        return Delivery.ACCEPTED


def run_progress_exchange(
    monkeypatch: pytest.MonkeyPatch,
    presentation: adapter_observation.Presentation,
    supervise: cabc.Callable[[socket.socket], None],
    metrics: metric_ports.MetricsPort | None = None,
) -> int:
    """Drive one real adapter exchange with a bounded supervisor thread.

    Returns
    -------
    int
        The adapter's compiler result after supervisor teardown.
    """
    from threading import Thread

    from test_adapter_metrics import _connected_adapter

    from buildlimits import adapter

    client, server = _connected_adapter(monkeypatch)
    failures = []

    def drive() -> None:
        """Surface peer assertion failures to the test's owning thread."""
        try:
            supervise(server)
        except (AssertionError, OSError) as error:
            failures.append(error)
            server.shutdown(1)

    peer = Thread(target=drive)
    with client, server:
        peer.start()
        try:
            result = adapter.run(
                adapter.Invocation(
                    ["rustc"],
                    cacheable=False,
                    env={"BUILD_LIMITS_HEARTBEAT_SECS": "0.01"},
                ),
                observation=adapter.RunObservation(presentation=presentation),
                metrics=metrics,
            )
        finally:
            peer.join(6)
    if peer.is_alive():
        pytest.fail("supervisor exchange did not complete")
    if failures:
        pytest.fail(str(failures))
    return result
