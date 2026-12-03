"""Health-reading faults on the server watch.

A backend's health answer is the only evidence that composition may proceed.
The watch journals a fault when it appears rather than on every poll, and the
message carries the backend's own bounded failure stage. These tests pin that
journal contract for a managed fault and for Trucker's staged health failure.
"""

import typing as typ

from test_server_watch import FakeServer, _watch

from buildlimits.sccache import SccacheError
from buildlimits.trucker import TruckerHealthError

if typ.TYPE_CHECKING:
    import pytest


def test_a_probe_fault_is_reported_once(capsys: pytest.CaptureFixture[str]) -> None:
    """A persisting fault is logged when it appears, not on every poll."""
    watch = _watch(FakeServer(reachable=SccacheError("cannot probe s.sock: EACCES")))
    watch.refresh_cache_mode()
    watch.refresh_cache_mode()
    lines = capsys.readouterr().err.splitlines()
    assert lines == [
        "build-limits-supervisor: cannot probe s.sock: EACCES; compiling directly"
    ], "the fault is named once"


def test_a_trucker_health_stage_reaches_the_journal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The bounded stage, not only the boolean, is what the operator reads."""
    watch = _watch(
        FakeServer(reachable=TruckerHealthError("probe_timeout")), mode="trucker"
    )

    watch.refresh_cache_mode()

    lines = capsys.readouterr().err.splitlines()
    assert lines == [
        (
            "build-limits-supervisor: trucker is unavailable (probe_timeout); "
            "compiling directly"
        )
    ], "the journal names the stage that failed"
