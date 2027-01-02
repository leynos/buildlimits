"""Closing the recorder's resources says what it could not hand over."""

from outcome_shell_test_support import FakeWriter

from buildlimits.nonblocking_child import ChildReaper
from buildlimits.outcome_ports import StoreResult
from buildlimits.outcome_resources import OutcomeResources


class _Writer(FakeWriter):
    """Hand over fixed results, stopping or not as told."""

    def __init__(self, results: tuple[StoreResult, ...], *, stops: bool) -> None:
        """Hold what the drain will return."""
        super().__init__()
        self._held = results
        self._stops = stops

    def results(self) -> tuple[StoreResult, ...]:
        """Drain the held results, once."""
        held, self._held = self._held, ()
        return held

    def close(self, timeout: float) -> bool:
        """Report the configured ending."""
        del timeout
        return self._stops


def test_a_result_that_cannot_be_taken_is_reported_and_the_rest_are_taken() -> None:
    """One warning counts the failures; no later result is lost to them."""
    results = tuple(
        StoreResult(operation, "none", 0, 0)
        for operation in ("load", "append", "compact", "seal")
    )
    taken: list[str] = []
    warnings: list[str] = []

    def take(result: StoreResult) -> None:
        """Refuse two of the four."""
        if result.operation in {"load", "compact"}:
            msg = "cannot publish"
            raise OSError(msg)
        taken.append(result.operation)

    resources = OutcomeResources(
        ChildReaper(),
        _Writer(results, stops=True),
        lambda: 0.0,
        warn=warnings.append,
    )

    assert resources.close(1.0, take), "the writer stopped"
    assert taken == ["append", "seal"], "the rest were still taken"
    assert warnings == [
        "cache outcomes: 2 store result(s) could not be reported at shutdown"
    ], "one bounded warning"


def test_a_writer_that_does_not_stop_is_reported_as_such() -> None:
    """The caller records the timeout; nothing is warned about the results."""
    warnings: list[str] = []
    resources = OutcomeResources(
        ChildReaper(), _Writer((), stops=False), lambda: 0.0, warn=warnings.append
    )

    assert not resources.close(0.0, lambda _result: None), "the writer is stuck"
    assert not warnings, "no result failed"
