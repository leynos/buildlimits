"""A cache reachability change is written at the priority that matches it."""

import typing as typ

import pytest
from priority_capture import capture_lines
from test_server_watch import FakeServer, _watch

from buildlimits import server_watch
from buildlimits.admission import Admission
from buildlimits.journal_priority import Priority
from buildlimits.sccache import SccacheError

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from conftest import RecordingSink

    from buildlimits.metrics import Metrics
    from buildlimits.server_watch import ServerWatch


def _probe_fault() -> ServerWatch:
    """Build a watch whose probe cannot read the server."""
    return _watch(FakeServer(reachable=SccacheError("EACCES")))


def _cache_returns() -> ServerWatch:
    """Build a watch that left cached composition and finds the server again."""
    return _watch(FakeServer(reachable=True), Admission(cached=False))


def _cache_goes_away() -> ServerWatch:
    """Build a watch whose in-scope cache has just become unreachable."""
    server = FakeServer(reachable=False, in_scope_work=True)
    return _watch(server, Admission(cached=True), mode="kache")


@pytest.mark.parametrize(
    ("build", "expected"),
    [
        pytest.param(_probe_fault, Priority.WARNING, id="probe fault warns"),
        pytest.param(_cache_returns, Priority.NOTICE, id="return is a notice"),
        pytest.param(_cache_goes_away, Priority.WARNING, id="loss warns"),
    ],
)
def test_a_reachability_change_is_written_at_its_priority(
    monkeypatch: pytest.MonkeyPatch,
    build: cabc.Callable[[], ServerWatch],
    expected: Priority,
) -> None:
    """Each change is one line, at the priority that suits its severity."""
    written = capture_lines(monkeypatch, server_watch)
    build().refresh_cache_mode()
    assert [priority for _, priority in written] == [expected], written


def _reachability_history(metric_sink: RecordingSink) -> str:
    """Spell the reachability records as one digit each, oldest first.

    Returns
    -------
    str
        ``1`` for a reachable record and ``0`` for an unreachable one.
    """
    return "".join(str(r["BUILD_LIMITS_REACHABLE"]) for r in metric_sink.records)


def test_a_cache_that_is_not_up_yet_at_start_up_is_not_a_loss(
    metrics: Metrics, metric_sink: RecordingSink
) -> None:
    """The supervisor starts before its cache, so a first miss loses nothing.

    The reachability record at ``reachable=0`` is written at warning priority,
    so a healthy start-up must not emit one while the cache has never served.
    The first reading that finds the cache emits the transition as usual.
    """
    server = FakeServer(reachable=False)
    watch = _watch(server, Admission(cached=False))
    watch.metrics = metrics
    watch.refresh_cache_mode()
    assert not _reachability_history(metric_sink), "a cache never composed is not lost"
    server.reachable = True
    watch.refresh_cache_mode()
    assert _reachability_history(metric_sink) == "1", "finding the cache is counted"
    server.reachable = False
    watch.refresh_cache_mode()
    watch.refresh_cache_mode()
    assert _reachability_history(metric_sink) == "10", "a real loss is a transition"
