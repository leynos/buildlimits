"""The owner-overlap fixture freezes settlement through existing command ports."""

import runpy
from pathlib import Path

import pytest
from test_drain_release_transaction import _release_scene
from test_server_watch import FakeServer, _watch

from buildlimits import service
from buildlimits.admission import Group


def test_fixture_keeps_watch_time_live_and_freezes_only_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow overlap probe retains tokens while observing the waiting owner."""
    ledger, _fakes, _ports = _release_scene()
    backend = FakeServer()
    watch = _watch(backend, ledger)
    now = [0.0]
    watch.clock = lambda: now[0]
    waiting, observed = tmp_path / "waiting", tmp_path / "observed"

    def serve(_argv: list[str]) -> int:
        """Drive the real watch command through the installed fixture ports."""
        assert not watch.release_drained_tokens(), "start the frozen interval"
        now[0] = 20.0
        assert not watch.release_drained_tokens(), "real time cannot mature the fixture"
        assert watch.clock() == pytest.approx(20.0), "watch deadlines retain real time"
        assert not observed.exists(), "unarmed readings produce no marker"
        ledger.groups["owner"] = Group("owner", 2, b"b", cached=True)
        backend.load = 1
        waiting.touch()
        assert not watch.release_drained_tokens(), "the overlap retains both tokens"
        assert observed.exists(), "the production decision confirms the overlap"
        return 0

    monkeypatch.setattr(service, "main", serve)
    fixture = runpy.run_path(
        str(Path(__file__).with_name("fixtures") / "observe_owner_poll.py")
    )
    with pytest.raises(SystemExit) as result:
        fixture["observe"](str(waiting), str(observed), "unused.toml")
    assert result.value.code == 0, "the fixture propagates service status"
