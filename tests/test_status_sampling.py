"""Bounded guard observations and shared authoritative recovery counts."""

import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from graceful_stop_helpers import build_running

from buildlimits import kache_guard, status, status_snapshot
from buildlimits.config import SupervisorConfig
from buildlimits.recovery_view import RecoveryView

if typ.TYPE_CHECKING:
    from buildlimits.admission_state import Counts
    from buildlimits.recovery_outlook import Outlook


@pytest.mark.parametrize(
    "case",
    [
        ("kache", False, "unavailable"),
        ("kache", True, "last_guard_poll"),
        ("direct", True, None),
    ],
)
def test_guard_status_uses_a_bounded_cached_reading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[typ.Literal["kache", "direct"], bool, str | None],
) -> None:
    """Sampling reads only cached guard evidence and bounds the reported PIDs."""
    mode, polled, source = case
    supervisor, groups = build_running(
        tmp_path, lambda: 10.0, settings=SupervisorConfig(cache_mode=mode)
    )

    reject_scan = mock.Mock(
        side_effect=AssertionError("status must only read the cached guard observation")
    )

    try:
        if polled:
            monkeypatch.setattr(kache_guard, "find", lambda *_args: tuple(range(1000)))
            groups.guard.observe(tmp_path, ())
        monkeypatch.setattr(kache_guard, "find", reject_scan)
        monkeypatch.setattr(kache_guard.Strays, "observe", reject_scan)
        monkeypatch.setattr(kache_guard.Strays, "refresh", reject_scan)
        snapshot = status.sample(supervisor, 10.0)
        document = status_snapshot.project(snapshot)
    finally:
        supervisor.selector.close()

    reject_scan.assert_not_called()
    assert snapshot.cache.stray_source == source, "identify the guard poll state"
    expected = list(range(512)) if source == "last_guard_poll" else []
    assert document["stray_kache_processes"] == expected, "bound only guarded readings"
    if source is None:
        assert not any(
            key.startswith("stray_kache_observation_") for key in document
        ), "unguarded status omits observation metadata"
    else:
        assert document["stray_kache_observation_source"] == source, (
            "project provenance"
        )
        assert document["stray_kache_observation_complete"] is False, (
            "a cached reading cannot prove completeness"
        )


def test_recovery_and_status_share_one_counts_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A status observation passes its frozen counts through recovery outlook."""
    supervisor, _groups = build_running(tmp_path, lambda: 10.0)
    counts = supervisor.admission.counts()
    observed = []
    original = supervisor.recovery.view.outlook
    monkeypatch.setattr(
        type(supervisor.admission),
        "counts",
        lambda self: observed.append(counts) or counts,
    )

    def outlook(self: RecoveryView, now: float, *, counts: Counts) -> Outlook:
        """Record the exact sample recovery receives."""
        assert counts is observed[0], "reuse the initial sample"
        return original(now, counts=counts)

    monkeypatch.setattr(RecoveryView, "outlook", outlook)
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
