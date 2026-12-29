"""Verify policy inputs come from selected capabilities and preserve diagnostics."""

import contextlib
from pathlib import Path
from unittest import mock

import pytest
from cache_recovery_machines import machine_for
from test_cache_capabilities import RemoteCache

from buildlimits import (
    cache_backend,
    cache_backends,
    recovery_reclaim,
    supervisor_outcome_setup,
    supervisor_outcomes,
    supervisor_wiring,
)
from buildlimits.config import SupervisorConfig
from buildlimits.effects import Exit, ReturnToken
from buildlimits.recovery_barrier import RecoveryBarrier
from buildlimits.request_labels import NO_LABELS, LabelSource
from buildlimits.supervisor import Supervisor, SupervisorPorts


@pytest.mark.parametrize("detached", [False, True])
def test_admission_retains_only_selected_detached_work(*, detached: bool) -> None:
    """Abnormal completion holds the token only when work can outlive its scope."""
    backend = RemoteCache() if detached else cache_backend.DirectCache()
    admission = supervisor_wiring.admission_for(
        SupervisorConfig(cache_mode="direct"), backend
    )
    admission.cached = True
    admission.submit(1)
    admission.token_arrived(b"t")
    admission.leader_exited("g1", Exit(signal=9))
    effects = admission.group_emptied("g1")
    assert (ReturnToken(b"t") in effects) is not detached, (
        "selected capability owns token lifetime"
    )


@pytest.mark.parametrize("present", [False, True])
def test_recovery_outlook_uses_control_presence(
    tmp_path: Path, *, present: bool
) -> None:
    """Production readings derive automatic eligibility from the control port."""
    machine, _ = machine_for(tmp_path)
    if not present:
        machine.cache = None
    assert machine.describe(0.0)["automatic"] is present, (
        "control presence defines detached eligibility"
    )


def test_marker_removal_fault_names_the_barrier(tmp_path: Path) -> None:
    """Filesystem refusal reports the path without changing marker ownership."""
    marker = tmp_path / "hold"
    marker.touch()
    error = PermissionError("permission denied")
    text = recovery_reclaim.restart_fault(error, RecoveryBarrier(marker))
    assert str(marker) in text and str(error) in text, (
        "diagnostic names failed operation and reason"
    )
    assert marker.exists(), "describing refusal cannot clear exclusion"


def test_label_source_follows_selection_with_direct_display_mode() -> None:
    """An alternate composition supplies labels without relying on a mode name."""
    seen: list[int] = []

    def select_labels(process_id: int) -> LabelSource:
        """Record the selected owner and return the inert label source."""
        seen.append(process_id)
        return NO_LABELS

    selected = cache_backends.Backends(
        cache_backend.DirectCache(), labels=select_labels
    )
    with contextlib.closing(
        Supervisor(
            SupervisorConfig(cache_outcomes="record"),
            ports=SupervisorPorts(backends=selected),
        )
    ) as supervisor:
        with mock.patch.object(supervisor_outcomes, "OutcomeShell"):
            wiring = supervisor_outcome_setup.build_shell(supervisor)
        assert wiring.labels is NO_LABELS, "recording consumes the selected source"
        assert seen == [supervisor.groups.process_id], (
            "selection gets the process identity"
        )
