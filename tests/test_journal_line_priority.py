"""Diagnostic lines about a fault carry the priority journald reads from them."""

import errno
import io
import os
import selectors
import sys
import typing as typ
from pathlib import Path

import pytest
from cache_recovery_machines import machine_for
from drain_fault_helpers import Journal, blank
from groups_helpers import refuse_fork
from listener_helpers import watched_listener
from request_helpers import launch_pending

from buildlimits import journal, launch, recovery_guidance, recovery_reclaim
from buildlimits.cache_backend import LiveCacheWorkError
from buildlimits.config import SupervisorConfig
from buildlimits.descriptor_budget import DescriptorBudget
from buildlimits.drain_faults import DRAIN_FAILURE_LIMIT, record_fault
from buildlimits.groups import Groups
from buildlimits.journal_priority import Priority
from buildlimits.journal_stream import JOURNAL_STREAM_VARIABLE, line_prefix
from buildlimits.metrics import Metrics
from buildlimits.recovery_barrier import RecoveryBarrier
from buildlimits.recovery_policy import State
from buildlimits.sccache import SccacheError
from buildlimits.supervisor import Supervisor

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.systemd import UserManager

ERR = "<3>"
WARNING = "<4>"


class JournalStderr:
    """Read what the process wrote to the standard error systemd would connect."""

    def __init__(
        self, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Remember the descriptor capture that stands in for the journal."""
        self.capfd = capfd
        self.monkeypatch = monkeypatch

    def connect(self) -> typ.Self:
        """Name the current standard error as systemd's journal stream.

        Pytest swaps the capture file between its setup and call phases, so the
        device and inode must be read from the phase that writes the lines.

        Returns
        -------
        JournalStderr
            This reader, so a test can connect and read in one expression.
        """
        status = os.fstat(sys.stderr.fileno())
        self.monkeypatch.setenv(
            JOURNAL_STREAM_VARIABLE, f"{status.st_dev}:{status.st_ino}"
        )
        return self

    def written_by(self, action: cabc.Callable[[], object]) -> list[str]:
        """Connect the journal stream, run ``action`` and read what it wrote.

        Returns
        -------
        list[str]
            The lines written, prefixes included.
        """
        self.connect()
        action()
        return self.lines()

    def lines(self) -> list[str]:
        """Read back every line written since the last read, prefixes included."""
        return self.capfd.readouterr().err.splitlines()


@pytest.fixture
def journal_stderr(
    capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> JournalStderr:
    """Provide the journal stream stand-in; a test connects it when it runs."""
    return JournalStderr(capfd, monkeypatch)


def test_a_priority_prefix_reaches_only_the_journal_stream(tmp_path: Path) -> None:
    """A terminal or a file never shows a literal ``<4>``."""
    elsewhere = io.StringIO()
    assert not line_prefix(Priority.WARNING, elsewhere, {}), "not a journal stream"
    with (tmp_path / "f").open("w", encoding="utf-8") as stream:
        status = os.fstat(stream.fileno())
        environ = {JOURNAL_STREAM_VARIABLE: f"{status.st_dev}:{status.st_ino}"}
        assert line_prefix(Priority.WARNING, stream, environ) == "<4>", "journal"
        assert not line_prefix(Priority.INFO, stream, environ), "default priority"


@pytest.mark.parametrize(
    ("priority", "prefix"),
    [(Priority.ERR, ERR), (Priority.INFO, "")],
    ids=["error-is-prefixed", "default-is-unchanged"],
)
def test_log_applies_the_priority_on_the_journal_stream(
    journal_stderr: JournalStderr, priority: Priority, prefix: str
) -> None:
    """The one writer applies the priority, so no call site builds a prefix."""
    lines = journal_stderr.written_by(
        lambda: journal.log("something failed", priority=priority)
    )
    assert lines == [f"{prefix}build-limits-supervisor: something failed"], lines


type Scenario = cabc.Callable[[Path, pytest.MonkeyPatch], None]


def _exhaustion(_tmp: Path, _patch: pytest.MonkeyPatch) -> None:
    """Report a recovery step that ran out of retries."""
    recovery_guidance.report_exhaustion("stopping", Metrics())


def _deadline_stop(_tmp: Path, _patch: pytest.MonkeyPatch) -> None:
    """Report a cache stop taken on the roots deadline."""
    recovery_guidance.report_deadline_stop(30.0, "stopping", Metrics())


def _opened_recovery(tmp: Path, _patch: pytest.MonkeyPatch) -> None:
    """Open a manual recovery transaction."""
    machine_for(tmp)[0].request("manual", 0.0)


def _failed_recovery_step(tmp: Path, _patch: pytest.MonkeyPatch) -> None:
    """Fail one recovery step, which will be retried."""
    machine, cache = machine_for(tmp)
    machine.replace_state_for_test(State("stopping"))
    cache.manager_down = True
    machine.tick(0.0)


def _unreadable_reclaim(tmp: Path, patch: pytest.MonkeyPatch) -> None:
    """Meet an unreadable barrier while reclaiming an interrupted recovery."""

    def unreadable(_self: Path, **_kwargs: object) -> typ.NoReturn:
        """Fail every inspection as an unreadable runtime directory does."""
        raise PermissionError(errno.EACCES, "Permission denied")

    patch.setattr(Path, "stat", unreadable)
    recovery_reclaim.reclaim_after_accounting(
        cache_mode="sccache",
        barrier=RecoveryBarrier(tmp / "barrier"),
        cache=machine_for(tmp)[0].cache,
    )


def _unhealthy(_tmp: Path, _patch: pytest.MonkeyPatch) -> None:
    """Make the supervisor unhealthy, which blocks admission."""
    instance = Supervisor(SupervisorConfig())
    with instance.selector:
        instance._unhealthy("injected control fault")


def _listener_pressure(_tmp: Path, _patch: pytest.MonkeyPatch) -> None:
    """Pause the listener for descriptor pressure."""
    with watched_listener(lambda: 0.0) as (_selector, listener, pressure):
        pressure.pause(listener, errno.EMFILE, DescriptorBudget(), 0)


def _unplaceable_scope(_tmp: Path, patch: pytest.MonkeyPatch) -> None:
    """Fail to start a held child, so the group cannot be placed."""
    patch.setattr(launch, "spawn_held", refuse_fork)
    with selectors.DefaultSelector() as selector:
        groups = Groups(
            SupervisorConfig(), typ.cast("UserManager", object()), selector, lambda: 0.0
        )
        groups.slice_dir = Path("/sys/fs/cgroup/compilers.slice")
        entry = launch_pending(("/bin/sccache", "rustc", "-vV"), cacheable=False)
        groups.place(entry, "g1", cached=False)


SCENARIOS: dict[str, tuple[Scenario, str]] = {
    "recovery-exhausted": (_exhaustion, ERR),
    "recovery-roots-deadline": (_deadline_stop, WARNING),
    "recovery-opened": (_opened_recovery, WARNING),
    "recovery-step-failed": (_failed_recovery_step, WARNING),
    "reclaim-unreadable": (_unreadable_reclaim, WARNING),
    "unhealthy": (_unhealthy, WARNING),
    "listener-pressure": (_listener_pressure, WARNING),
    "scope-not-placed": (_unplaceable_scope, ERR),
}


@pytest.mark.parametrize("site", SCENARIOS)
def test_a_fault_line_carries_the_priority_of_its_meaning(
    journal_stderr: JournalStderr,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    site: str,
) -> None:
    """Each fault or recovery line is written at the priority the table names."""
    scenario, prefix = SCENARIOS[site]
    lines = journal_stderr.written_by(lambda: scenario(tmp_path, monkeypatch))
    assert lines[0].startswith(prefix), f"{prefix!r} expected: {lines}"


def test_a_drain_fault_is_a_warning_and_its_guidance_an_error() -> None:
    """The drain port receives the priority of each line it is asked to write."""
    state, port, ports = blank()
    for _ in range(DRAIN_FAILURE_LIMIT):
        record_fault(state, SccacheError("unavailable"), ports)
    assert port.priorities == [Priority.WARNING, Priority.ERR], (
        "the fault warns once; exhausted retries ask the operator to act"
    )


def test_a_pending_automatic_recovery_keeps_the_guidance_a_warning() -> None:
    """Guidance that is only a fallback does not demand an operator."""
    journal_port = Journal()
    state, _port, ports = blank()
    ports = type(ports)(
        clock=ports.clock,
        journal=journal_port,
        automatic_recovery_pending=lambda: True,
    )
    for _ in range(DRAIN_FAILURE_LIMIT):
        record_fault(state, LiveCacheWorkError("roots=2", roots=2), ports)
    assert journal_port.priorities[-1] is Priority.WARNING, "a fallback warns"
