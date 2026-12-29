"""Bounded guard observations and shared authoritative recovery counts."""

import json
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from graceful_stop_helpers import build_running
from hypothesis import given
from hypothesis import strategies as st

from buildlimits import (
    kache_guard,
    status,
    status_cli,
    status_readiness,
    status_snapshot,
    supervisor_status,
)
from buildlimits.admission_state import Counts
from buildlimits.config import SupervisorConfig
from buildlimits.recovery_policy import Phase, State
from buildlimits.recovery_view import RecoveryView

if typ.TYPE_CHECKING:
    from buildlimits.recovery_outlook import Outlook


@pytest.mark.parametrize(
    "case",
    [
        ("kache", False, "unavailable", 0),
        ("kache", True, "last_guard_poll", 0),
        ("kache", True, "last_guard_poll", 511),
        ("kache", True, "last_guard_poll", 512),
        ("kache", True, "last_guard_poll", 513),
        ("kache", True, "last_guard_poll", 1000),
        ("direct", True, None, 1000),
    ],
)
def test_guard_status_uses_a_bounded_cached_reading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: tuple[typ.Literal["kache", "direct"], bool, str | None, int],
) -> None:
    """Sampling reads only cached guard evidence and bounds the reported PIDs."""
    mode, polled, source, pid_count = case
    supervisor, groups = build_running(
        tmp_path, lambda: 10.0, settings=SupervisorConfig(cache_mode=mode)
    )

    reject_scan = mock.Mock(
        side_effect=AssertionError("status must only read the cached guard observation")
    )

    try:
        if polled:
            monkeypatch.setattr(
                kache_guard, "find", lambda *_args: tuple(range(pid_count))
            )
            groups.guard.observe(tmp_path, ())
        monkeypatch.setattr(kache_guard, "find", reject_scan)
        monkeypatch.setattr(kache_guard.Strays, "observe", reject_scan)
        monkeypatch.setattr(kache_guard.Strays, "refresh", reject_scan)
        snapshot = status.collect(supervisor_status.bind(supervisor), 10.0)
        document = status_snapshot.project(
            snapshot, readiness=status_readiness.classify(snapshot)
        )
        assert status_cli.main(["--json"], lambda: document, units=None) == 0, (
            "cached guard uncertainty leaves supervisor health unchanged"
        )
        assert json.loads(capsys.readouterr().out) == document, (
            "the command preserves provenance and the bounded PID list"
        )
        assert status_cli.main([], lambda: document, units=None) == 0, (
            "the human command retains the same health outcome"
        )
        human = capsys.readouterr().out
        if source is not None:
            expected_notice = (
                "kache guard observation unavailable"
                if source == "unavailable"
                else "incomplete and potentially stale"
            )
            assert expected_notice in human, "the operator sees observation limits"
        else:
            assert "kache guard observation" not in human, "direct mode has no guard"

    finally:
        supervisor.selector.close()

    reject_scan.assert_not_called()
    assert snapshot.cache.stray_source == source, "identify the guard poll state"
    expected = list(range(min(pid_count, 512))) if source == "last_guard_poll" else []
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
        snapshot = status.collect(supervisor_status.bind(supervisor), 10.0)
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
        (compiler,) = status.collect(supervisor_status.bind(supervisor), 10.0).groups
        assert compiler.label is None, "unknown label remains absent"
        assert compiler.directory is None, "unknown directory remains absent"
        assert compiler.admitted is None, "unknown start remains absent"
        assert compiler.metadata_available is bool(metadata), "retain provenance"
    finally:
        supervisor.selector.close()


def test_status_sample_keeps_transaction_diagnostics(tmp_path: Path) -> None:
    """Live status carries raw transaction text to the bounded projection."""
    supervisor, _groups = build_running(tmp_path, lambda: 10.0)
    fault = "cache\n\x1b[31mfailed" + "x" * 500
    supervisor.recovery.view.transaction.diagnostic_text = fault
    try:
        snapshot = status.collect(supervisor_status.bind(supervisor), 10.0)
        assert snapshot.recovery.diagnostic_text == fault, "sampling preserves evidence"
        document = status_snapshot.project(
            snapshot, readiness=status_readiness.classify(snapshot)
        )
        recovery = document["cache_recovery"]
        assert isinstance(recovery, dict), "the recovery projection is a mapping"
        assert recovery["last_fault"] == fault[:400], "the wire projection owns the cap"
    finally:
        supervisor.selector.close()


@given(
    queued=st.integers(0, 1000),
    held=st.integers(0, 1000),
    phase=st.sampled_from((
        "idle",
        "quiescing",
        "stopping",
        "accounting",
        "restarting",
    )),
)
def test_generated_counts_are_shared_with_recovery(
    tmp_path_factory: pytest.TempPathFactory, queued: int, held: int, phase: Phase
) -> None:
    """Changing admission and recovery values still samples counts only once."""
    root = tmp_path_factory.mktemp("shared-counts")
    supervisor, _groups = build_running(root, lambda: 10.0)
    counts = Counts(queued, held, held, 0, 0, max(1, held), 0)
    supervisor.recovery.view.transaction.commit(State(phase=phase))
    original = RecoveryView.outlook
    observed: list[Counts] = []

    def outlook(self: RecoveryView, now: float, *, counts: Counts) -> Outlook:
        """Observe the object used by recovery eligibility."""
        observed.append(counts)
        return original(self, now, counts=counts)

    try:
        with (
            mock.patch.object(
                type(supervisor.admission), "counts", return_value=counts
            ) as read,
            mock.patch.object(RecoveryView, "outlook", outlook),
        ):
            snapshot = status.collect(supervisor_status.bind(supervisor), 10.0)
        assert observed == [counts], "recovery receives one sample"
        assert observed[0] is snapshot.pool.counts, (
            "the typed snapshot shares that object"
        )
        read.assert_called_once_with()
        document = status_snapshot.project(
            snapshot, readiness=status_readiness.classify(snapshot)
        )
        assert (
            not {"pool_backend", "pool_scope", "capacity_source"} & document.keys()
        ), "live sampling preserves the legacy provenance branch"
    finally:
        supervisor.selector.close()
