"""Verify the recovery grace boundary during server-drain settlement.

A transient zero must interrupt root evidence during both retry backoff and
a due stop attempt, while the unsettled drain still retains its token.
"""

import typing as typ

import pytest
from cache_recovery_scenarios import busy_supervisor

if typ.TYPE_CHECKING:
    from pathlib import Path

STALE_SECONDS = 300.0


@pytest.mark.parametrize("offset", [1.0, 30.0], ids=["backoff", "due"])
def test_settling_zero_interrupts_visible_roots_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offset: float
) -> None:
    """A poll during settlement proves neither persistent roots nor safe stop."""
    with busy_supervisor(tmp_path, monkeypatch) as harness:
        harness.tick()
        harness.advance(STALE_SECONDS)
        harness.tick()
        del harness.supervisor.admission.groups["g2"]
        for _ in range(2):
            harness.advance(1.0)
            harness.tick()
        harness.advance(offset)
        harness.cache.visible_roots = 0
        harness.tick()
        assert harness.described()["roots_waited"] == 0, "the zero breaks grace"
        assert not harness.cache.verbs, "a settling fall cannot authorize a stop"
        harness.cache.visible_roots = 1
        harness.advance(1.0)
        harness.tick()
        assert harness.described()["roots_waited"] == 0, "no earlier time carries"
