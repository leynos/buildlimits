"""Default-off recording owns no process, file, socket or thread resource."""

import builtins
import socket
import subprocess
import threading
import typing as typ
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from buildlimits import supervisor_outcomes
from buildlimits.admission_state import snapshot
from buildlimits.journal import Journal
from buildlimits.journal_success import Summaries
from buildlimits.oom_rank import warning_ranker
from buildlimits.request_labels import NO_LABELS, RequestLabels
from buildlimits.supervisor_composition import label_setup
from buildlimits.supervisor_outcome_setup import FailedOutcomeShell, GroupEnding
from buildlimits.supervisor_outcomes import build_shell, start_labels

if typ.TYPE_CHECKING:
    from buildlimits.pending_request import Pending
    from buildlimits.supervisor import Supervisor
    from buildlimits.supervisor_outcomes import OutcomeDependencies


def test_off_mode_has_no_recording_resource_effects() -> None:
    """The null shell remains inert even when every resource is watched."""
    supervisor = SimpleNamespace(
        settings=SimpleNamespace(
            cache_outcomes="off", cache_mode="direct", compiler_oom_score_adj=800
        ),
        groups=SimpleNamespace(labels=None),
    )
    with (
        mock.patch.object(subprocess, "Popen") as popen,
        mock.patch.object(builtins, "open") as open_file,
        mock.patch.object(socket, "socket") as open_socket,
        mock.patch.object(threading, "Thread") as start_thread,
        mock.patch.object(Path, "open") as open_path,
    ):
        shell, _labels = build_shell(typ.cast("Supervisor", supervisor))
        shell.launched(typ.cast("Pending", object()), "g1")
        shell.emptied(GroupEnding("g1", True, True))
        shell.on_tick(0.0)
        assert shell.describe() is None, "default-off status remains absent"
        shell.close()

    for resource in (popen, open_file, open_socket, start_thread, open_path):
        resource.assert_not_called()


def test_a_disabled_recorder_installs_no_labels_and_touches_no_groups() -> None:
    """The wiring is a return value: nothing here assigns to the supervisor."""
    supervisor = SimpleNamespace(
        settings=SimpleNamespace(cache_outcomes="off", cache_mode="direct")
    )

    _shell, labels = build_shell(typ.cast("Supervisor", supervisor))

    assert labels is NO_LABELS, "an off recorder never labels a request"
    assert not hasattr(supervisor, "groups"), "build_shell does not reach into groups"


def _recording_supervisor(tmp_path: Path, cache_mode: str) -> SimpleNamespace:
    """Describe a supervisor that records outcomes and has a sentinel group set."""
    return SimpleNamespace(
        settings=SimpleNamespace(
            cache_outcomes="record",
            cache_mode=cache_mode,
            compiler_oom_score_adj=0,
            journal_success_records="each",
            socket_path=tmp_path / "run" / "supervisor.sock",
        ),
        groups=SimpleNamespace(
            labels="untouched", process_id=4242, oom_ranker=warning_ranker()
        ),
        _metric=mock.Mock(),
        admission=SimpleNamespace(counts=lambda: snapshot((), 0, 2)),
        summaries=Summaries.from_setting("each"),
        metrics=SimpleNamespace(emit=lambda *_a, **_k: None),
    )


@pytest.mark.parametrize(
    ("cache_mode", "is_labelled"), [("sccache", True), ("kache", False)]
)
def test_the_wiring_returns_the_unstarted_label_source_to_the_caller(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cache_mode: str,
    is_labelled: bool,
) -> None:
    """Only sccache recording labels requests; the caller installs and starts it."""
    seen: list[object] = []

    class _Shell:
        """A shell that only records the label source it was given."""

        def __init__(
            self, _supervisor: object, *, dependencies: OutcomeDependencies
        ) -> None:
            """Keep the dependencies' label source."""
            seen.append(dependencies.labels)

    monkeypatch.setattr(supervisor_outcomes, "OutcomeShell", _Shell)
    supervisor = _recording_supervisor(tmp_path, cache_mode)

    shell, labels = build_shell(typ.cast("Supervisor", supervisor))

    assert isinstance(shell, _Shell), "the active shell was built"
    assert seen == [labels], "the shell reports the same source the groups will use"
    assert isinstance(labels, RequestLabels) is is_labelled, labels
    assert not (tmp_path / "run" / "markers").exists(), "a builder starts nothing"
    assert supervisor.groups.labels == "untouched", "build_shell assigns nothing"


def test_a_failed_recorder_returns_the_never_labelling_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The fallback is part of the return value, in the one place it is applied."""
    monkeypatch.setattr(
        supervisor_outcomes, "OutcomeShell", mock.Mock(side_effect=OSError("no store"))
    )
    supervisor = _recording_supervisor(tmp_path, "sccache")

    shell, labels = build_shell(typ.cast("Supervisor", supervisor))

    assert isinstance(shell, FailedOutcomeShell), "recording failed closed"
    assert labels is NO_LABELS, "no request is labelled without a recorder"
    assert supervisor.groups.labels == "untouched", "build_shell assigns nothing"


def _start(labels: RequestLabels) -> SimpleNamespace:
    """Start ``labels`` as the supervisor does, and return the supervisor stub.

    Returns
    -------
    SimpleNamespace
        The stand-in supervisor whose ``groups.labels`` is what remained.
    """
    supervisor = SimpleNamespace(
        groups=SimpleNamespace(labels=labels),
        settings=SimpleNamespace(cache_mode="direct"),
    )
    supervisor.groups.labels = start_labels(
        supervisor.groups.labels,
        label_setup(typ.cast("Supervisor", supervisor), Journal()),
    )
    return supervisor


def test_starting_the_labels_creates_the_directory_and_sweeps_old_markers(
    tmp_path: Path,
) -> None:
    """The start-up step is where the marker directory is made and emptied."""
    labels = RequestLabels(tmp_path / "run", 4242)
    stale = tmp_path / "run" / "markers" / "1-g1"
    stale.parent.mkdir(parents=True)
    stale.write_text("probe\n", encoding="utf-8")
    supervisor = _start(labels)

    assert supervisor.groups.labels is labels, "a source that started is kept"
    assert stale.parent.is_dir(), "the directory exists"
    assert not stale.exists(), "a marker an earlier process left is deleted"


def test_labels_that_cannot_start_leave_every_request_on_the_counter_window(
    tmp_path: Path,
) -> None:
    """A marker directory that cannot be made must not stop the supervisor."""
    blocker = tmp_path / "run"
    blocker.write_text("not a directory", encoding="utf-8")
    supervisor = _start(RequestLabels(blocker, 4242))

    assert supervisor.groups.labels is NO_LABELS, "no request is labelled"
