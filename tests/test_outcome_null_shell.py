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

from buildlimits import supervisor_outcome_setup, supervisor_outcomes
from buildlimits.outcome_queries import PeerServerProcess, SccacheStatistics
from buildlimits.request_labels import NO_LABELS, RequestLabels
from buildlimits.supervisor_outcome_setup import FailedOutcomeShell, GroupEnding
from buildlimits.supervisor_outcomes import build_shell, start_labels

if typ.TYPE_CHECKING:
    from buildlimits.pending_request import Pending
    from buildlimits.supervisor import Supervisor
    from buildlimits.supervisor_outcomes import OutcomeDependencies


def test_off_mode_has_no_recording_resource_effects() -> None:
    """The null shell remains inert even when every resource is watched."""
    supervisor = SimpleNamespace(
        settings=SimpleNamespace(cache_outcomes="off"),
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
    supervisor = SimpleNamespace(settings=SimpleNamespace(cache_outcomes="off"))

    _shell, labels = build_shell(typ.cast("Supervisor", supervisor))

    assert labels is NO_LABELS, "an off recorder never labels a request"
    assert not hasattr(supervisor, "groups"), "build_shell does not reach into groups"


def _recording_supervisor(tmp_path: Path, cache_mode: str) -> SimpleNamespace:
    """Describe a supervisor that records outcomes and has a sentinel group set."""
    return SimpleNamespace(
        settings=SimpleNamespace(
            cache_outcomes="record",
            cache_mode=cache_mode,
            sccache_executable="sccache",
            sccache_socket=tmp_path / "sccache.sock",
            socket_path=tmp_path / "run" / "supervisor.sock",
        ),
        groups=SimpleNamespace(labels="untouched", process_id=4242),
        metrics=SimpleNamespace(emit=lambda *_a, **_k: None),
    )


def test_the_wiring_returns_the_unstarted_label_source_to_the_caller(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Only sccache recording labels requests; the caller installs and starts it."""
    seen: list[OutcomeDependencies] = []

    class _Shell:
        """A shell that only records the label source it was given."""

        def __init__(
            self, _supervisor: object, *, dependencies: OutcomeDependencies
        ) -> None:
            """Keep the dependencies' label source."""
            seen.append(dependencies)

    monkeypatch.setattr(supervisor_outcomes, "OutcomeShell", _Shell)
    supervisor = _recording_supervisor(tmp_path, "sccache")

    with mock.patch.object(
        supervisor_outcome_setup, "RequestLabels", wraps=RequestLabels
    ) as labels_factory:
        shell, labels = build_shell(typ.cast("Supervisor", supervisor))

    assert isinstance(shell, _Shell), "the active shell was built"
    assert len(seen) == 1, "the shell receives one complete dependency set"
    dependencies = seen[0]
    assert dependencies.labels is labels, "the shell and caller share one label source"
    assert isinstance(labels, RequestLabels), labels
    assert labels_factory.call_args_list == [
        mock.call(supervisor.settings.socket_path.parent, supervisor.groups.process_id)
    ], "labels use the supervisor runtime directory and process id"
    assert isinstance(dependencies.statistics, SccacheStatistics), (
        "sccache recording owns the statistics child"
    )
    assert dependencies.statistics._environment["SCCACHE_SERVER_UDS"] == str(
        supervisor.settings.sccache_socket
    ), "the statistics child connects to the configured sccache server"
    assert isinstance(dependencies.server, PeerServerProcess), (
        "sccache recording owns the server-generation probe"
    )
    assert dependencies.server._socket_path == supervisor.settings.sccache_socket, (
        "the server probe uses the same configured socket"
    )
    assert dependencies.reaper is not None, "the composition root owns one reaper"
    assert dependencies.statistics._reaper is dependencies.reaper, (
        "the statistics child uses the shell's shared reaper"
    )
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
    supervisor = SimpleNamespace(groups=SimpleNamespace(labels=labels))
    start_labels(typ.cast("Supervisor", supervisor))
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


@pytest.mark.parametrize("mode", ["kache", "direct"])
def test_unsupported_recording_cannot_fall_back_to_sccache(
    tmp_path: Path, mode: str
) -> None:
    """Even a caller bypassing config validation cannot borrow another cache."""
    supervisor = _recording_supervisor(tmp_path, mode)
    with mock.patch("buildlimits.supervisor_outcome_setup.SccacheStatistics") as child:
        shell, labels = build_shell(typ.cast("Supervisor", supervisor))
    child.assert_not_called()
    assert isinstance(shell, FailedOutcomeShell), "unsupported recording fails closed"
    assert labels is NO_LABELS, "there is no shim evidence for this backend"
