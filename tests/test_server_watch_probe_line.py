"""A cache probe that fails once is worded by the state it leaves."""

import typing as typ

from test_server_watch import FakeServer, _watch

from buildlimits.admission import Admission
from buildlimits.sccache import SccacheError

if typ.TYPE_CHECKING:
    import pytest


def test_a_first_failed_probe_does_not_claim_direct_compilation(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A lone failure keeps composition, so the line must not say it ended."""
    watch = _watch(
        FakeServer(reachable=SccacheError("cannot probe s.sock: EACCES")),
        Admission(cached=True),
    )
    watch.refresh_cache_mode()
    err = capsys.readouterr().err
    assert watch.admission.cached, "one failed probe keeps composition"
    assert "compiling directly" not in err, err
    assert "cannot probe s.sock: EACCES" in err, "the fault is still named"
    watch.refresh_cache_mode()
    assert not watch.admission.cached, "the second failure withdraws composition"
    assert "compiling directly" in capsys.readouterr().err, (
        "the line that says so is written when composition really ends"
    )
