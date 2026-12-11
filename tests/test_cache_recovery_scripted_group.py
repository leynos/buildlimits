"""The scripted cache double must not turn each query into a disk write."""

import subprocess
from pathlib import Path
from unittest import mock

from cache_recovery_helpers import CacheState, runner_for


def _show(state: CacheState, count: int) -> None:
    """Ask the scripted manager for the unit's properties ``count`` times."""
    run = runner_for(state)
    for _ in range(count):
        finished = run(["systemctl", "--user", "show", "cache.service"])
        assert isinstance(finished, subprocess.CompletedProcess), "the query answers"


def test_repeated_queries_write_the_control_group_once_per_change(
    tmp_path: Path,
) -> None:
    """A recovery test makes thousands of queries; only a change rewrites a file.

    Each rewrite truncates the file, and on a host whose disk is busy that
    open waits behind unrelated writes, so a test that polls the double for
    hundreds of ticks took over a minute for work that needs none.
    """
    group = tmp_path / "cgroup"
    group.mkdir()
    state = CacheState()
    state.record(group)

    with mock.patch.object(Path, "write_text", autospec=True) as write_text:
        _show(state, 50)
        state.active = False
        _show(state, 50)

    assert write_text.call_count == 2, "one write per observable change"
