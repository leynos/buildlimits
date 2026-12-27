"""Bounded guard observations and shared authoritative recovery counts."""

import types
import typing as typ
from pathlib import Path

import pytest
from graceful_stop_helpers import build_running

from buildlimits import status
from buildlimits.cache_recovery import CacheRecovery

if typ.TYPE_CHECKING:
    from buildlimits.admission_state import Counts
    from buildlimits.recovery_outlook import Outlook
    from buildlimits.supervisor import Supervisor


def test_guard_status_uses_a_bounded_cached_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A diagnostic cannot trigger a new slice scan or copy unbounded PID data."""
    monkeypatch.setattr(status.kache_guard, "guarded", lambda groups: True)
    groups = types.SimpleNamespace(guard=types.SimpleNamespace(pids=tuple(range(1000))))
    supervisor = typ.cast("Supervisor", types.SimpleNamespace(groups=groups))
    assert status._stray_kache_processes(supervisor) == list(range(512)), (
        "bound the cached PID list"
    )


def test_recovery_and_status_share_one_counts_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A status observation passes its frozen counts through recovery outlook."""
    supervisor, _groups = build_running(tmp_path, lambda: 10.0)
    counts = supervisor.admission.counts()
    observed = []
    original = supervisor.recovery.outlook
    monkeypatch.setattr(
        type(supervisor.admission),
        "counts",
        lambda self: observed.append(counts) or counts,
    )

    def outlook(self: CacheRecovery, now: float, *, counts: Counts) -> Outlook:
        """Record the exact sample recovery receives."""
        assert counts is observed[0], "reuse the initial sample"
        return original(now, counts=counts)

    monkeypatch.setattr(CacheRecovery, "outlook", outlook)
    try:
        snapshot = status.sample(supervisor, 10.0)
        assert snapshot.pool.counts is counts, "report the same sample"
        assert observed == [counts], "read counts exactly once"
    finally:
        supervisor.selector.close()


@pytest.mark.parametrize(
    "metadata",
    [{}, {"label": 17, "directory": False, "admitted": "unknown"}],
)
def test_retained_compiler_metadata_preserves_unknown_values(
    tmp_path: Path, metadata: dict[str, object]
) -> None:
    """Missing and invalid retained metadata never invent a compiler identity."""
    supervisor, _groups = build_running(tmp_path, lambda: 10.0)
    supervisor.requests.pending.clear()
    supervisor.requests.completed_metadata["g1"] = metadata
    try:
        (compiler,) = status.sample(supervisor, 10.0).groups
        assert compiler.label is None, "unknown label remains absent"
        assert compiler.directory is None, "unknown directory remains absent"
        assert compiler.admitted is None, "unknown start remains absent"
        assert compiler.metadata_available is bool(metadata), "retain provenance"
    finally:
        supervisor.selector.close()
