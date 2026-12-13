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
